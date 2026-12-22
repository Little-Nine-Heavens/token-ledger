use crate::catalog::{
    app_meta, cost_status_label, expand_tilde, mode_label, pretty_path, APP_IDS, VERSION,
};
use crate::db::{AppStatusFull, Store};
use crate::model::EventRow;
use crate::pricing::{
    build_price_lookup, builtin_price_meta, cache_savings_for_event, config_public_json, cost_for_event,
    effective_model_entry, is_free_model, load_config, prices_to_json, save_config, Config,
    FREE_MODEL_POLICY_NOTICE, PRICE_FIELDS, PRICE_SNAPSHOT_DATE, price_field_label,
};
use crate::scanner;
use chrono::{Duration, Local, NaiveDate, TimeZone};
use serde_json::{json, Map, Value as JsonValue};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, RwLock};

pub const RANGE_KEYS: [&str; 5] = ["all", "90d", "30d", "7d", "today"];
pub const BILLING_REFERENCE_LABEL: &str = "API 标价参考（非官方账单）";
pub const BILLING_REFERENCE_NOTICE: &str = "页面费用按公开 API 单价快照折算，仅用于横向比较，不是厂商官方账单。订阅套餐（例如本地检测到的 Codex ChatGPT Plus）按套餐月费与官方额度计，不应把这里的参考金额当作实际扣款。";

fn now_ts() -> i64 {
    Local::now().timestamp()
}

fn today() -> NaiveDate {
    Local::now().date_naive()
}

fn date_str(d: NaiveDate) -> String {
    d.format("%Y-%m-%d").to_string()
}

fn fmt_ts(ts: i64) -> String {
    Local
        .timestamp_opt(ts, 0)
        .single()
        .map(|dt| dt.format("%Y-%m-%d %H:%M:%S").to_string())
        .unwrap_or_default()
}

fn fmt_thousands(n: i64) -> String {
    let neg = n < 0;
    let digits = n.unsigned_abs().to_string();
    let mut out = String::new();
    let len = digits.len();
    for (idx, ch) in digits.chars().enumerate() {
        if idx > 0 && (len - idx) % 3 == 0 {
            out.push(',');
        }
        out.push(ch);
    }
    if neg {
        format!("-{}", out)
    } else {
        out
    }
}

fn py_float_str(v: f64) -> String {
    if !v.is_finite() {
        return "".to_string();
    }
    if v == 0.0 {
        return if v.is_sign_negative() { "-0.0".to_string() } else { "0.0".to_string() };
    }
    let abs = v.abs();
    if abs < 1e-4 || abs >= 1e16 {
        // 对齐 Python 的 repr(float)：科学计数法，指数带符号且至少两位。
        let s = format!("{:e}", v);
        if let Some((mant, exp)) = s.split_once('e') {
            let exp_num: i32 = exp.parse().unwrap_or(0);
            return format!("{}e{}{:02}", mant, if exp_num < 0 { "-" } else { "+" }, exp_num.abs());
        }
        return s;
    }
    let s = format!("{}", v);
    if s.contains('.') || s.contains('e') || s.contains('E') {
        s
    } else {
        format!("{}.0", s)
    }
}

fn rounded_float(v: f64, digits: usize) -> f64 {
    // 与 Python round(float, ndigits) 对齐：按十进制目标位数正确舍入后再转回 f64。
    format!("{:.*}", digits, v).parse::<f64>().unwrap_or(v)
}

fn rounded_str(v: f64, digits: usize) -> String {
    py_float_str(rounded_float(v, digits))
}

fn range_bounds(range_key: &str, today: NaiveDate) -> Result<(Option<String>, String, String), String> {
    match range_key {
        "all" => Ok((None, date_str(today), "全部时间".into())),
        "today" => Ok((Some(date_str(today)), date_str(today), "今天".into())),
        "7d" | "30d" | "90d" => {
            let days: i64 = range_key[..range_key.len() - 1].parse().unwrap_or(0);
            let start = today - Duration::days(days - 1);
            Ok((Some(date_str(start)), date_str(today), format!("近 {} 天", days)))
        }
        _ => Err("不支持的时间范围".into()),
    }
}

fn cost_status(priced_tokens: i64, unknown_tokens: i64, recorded_tokens: i64, estimated_tokens: i64) -> &'static str {
    if priced_tokens <= 0 {
        "unpriced"
    } else if unknown_tokens > 0 {
        "partial"
    } else if recorded_tokens > 0 && estimated_tokens > 0 {
        "mixed"
    } else if estimated_tokens > 0 {
        "estimated"
    } else {
        "recorded"
    }
}

fn streaks(active_dates: &HashSet<String>, today: NaiveDate) -> (i64, i64) {
    let today_s = date_str(today);
    let mut dates: Vec<String> = active_dates
        .iter()
        .filter(|d| !d.is_empty() && d.as_str() <= today_s.as_str())
        .cloned()
        .collect();
    dates.sort();
    let mut longest = 0i64;
    let mut running = 0i64;
    let mut prev: Option<NaiveDate> = None;
    for day_str in &dates {
        let Ok(current) = NaiveDate::parse_from_str(day_str, "%Y-%m-%d") else {
            continue;
        };
        if let Some(p) = prev {
            if (current - p).num_days() == 1 {
                running += 1;
            } else {
                running = 1;
            }
        } else {
            running = 1;
        }
        longest = longest.max(running);
        prev = Some(current);
    }
    let mut cursor = if active_dates.contains(&today_s) {
        today
    } else {
        today - Duration::days(1)
    };
    let mut current_streak = 0i64;
    while active_dates.contains(&date_str(cursor)) {
        current_streak += 1;
        cursor -= Duration::days(1);
    }
    (current_streak, longest)
}

#[derive(Clone, Default)]
struct TokenTotals {
    input_tokens: i64,
    cache_read_tokens: i64,
    cache_write_tokens: i64,
    output_tokens: i64,
    reasoning_tokens: i64,
    unknown_tokens: i64,
    total_tokens: i64,
    calls: i64,
}

impl TokenTotals {
    fn add_row(&mut self, ev: &EventRow) {
        self.input_tokens += ev.input_tokens;
        self.cache_read_tokens += ev.cache_read_tokens;
        self.cache_write_tokens += ev.cache_write_tokens;
        self.output_tokens += ev.output_tokens;
        self.reasoning_tokens += ev.reasoning_tokens;
        self.unknown_tokens += ev.unknown_tokens;
        self.total_tokens += ev.total_tokens;
        self.calls += ev.calls;
    }
}

#[derive(Clone)]
struct EventView {
    row: EventRow,
    cost_usd: Option<f64>,
    cost_status: &'static str,
    cache_savings_usd: f64,
}

#[derive(Clone, Default)]
struct AppAgg {
    totals: TokenTotals,
    sessions: HashSet<String>,
    models: HashSet<String>,
    active_days: HashSet<String>,
    events: i64,
    first_date: Option<String>,
    last_date: Option<String>,
    cost_usd: f64,
    cost_recorded_usd: f64,
    cost_estimated_usd: f64,
    cost_unknown_tokens: i64,
    priced_tokens: i64,
    recorded_tokens: i64,
    estimated_tokens: i64,
    cache_savings_usd: f64,
}

#[derive(Clone)]
struct ModelAgg {
    totals: TokenTotals,
    sessions: HashSet<String>,
    app_tokens: BTreeMap<String, i64>,
    events: i64,
    first_date: String,
    last_date: String,
    cost_usd: f64,
    cost_recorded_usd: f64,
    cost_estimated_usd: f64,
    cost_unknown_tokens: i64,
    priced_tokens: i64,
    recorded_tokens: i64,
    estimated_tokens: i64,
    cache_savings_usd: f64,
}

#[derive(Clone)]
struct DailyAgg {
    date: String,
    total: i64,
    calls: i64,
    events: i64,
    cost_usd: f64,
    cost_unknown_tokens: i64,
    app_tokens: BTreeMap<String, i64>,
}

#[derive(Default)]
struct OrderedCounter {
    order: Vec<String>,
    counts: HashMap<String, i64>,
}

impl OrderedCounter {
    fn add(&mut self, key: &str) {
        if !self.counts.contains_key(key) {
            self.order.push(key.to_string());
        }
        *self.counts.entry(key.to_string()).or_insert(0) += 1;
    }

    fn most_common(&self) -> Option<String> {
        let mut best: Option<(&String, i64)> = None;
        for key in &self.order {
            let count = *self.counts.get(key).unwrap_or(&0);
            match best {
                None => best = Some((key, count)),
                Some((_, bc)) if count > bc => best = Some((key, count)),
                _ => {}
            }
        }
        best.map(|(k, _)| k.clone())
    }
}

#[derive(Default)]
struct SessionAgg {
    app: String,
    session_id: String,
    projects: OrderedCounter,
    first_ts: i64,
    last_ts: i64,
    totals: TokenTotals,
    models: HashMap<String, i64>,
    events: i64,
    measurements: HashSet<String>,
    cost_usd: f64,
    cost_recorded_usd: f64,
    cost_estimated_usd: f64,
    cost_unknown_tokens: i64,
    priced_tokens: i64,
    recorded_tokens: i64,
    estimated_tokens: i64,
}

pub struct Service {
    pub data_dir: PathBuf,
    pub home: String,
    pub web_index: PathBuf,
    refresh_lock: Mutex<()>,
    config: RwLock<Config>,
    config_generation: AtomicU64,
    overview_cache: RwLock<HashMap<String, JsonValue>>,
}

fn json_truthy(v: Option<&JsonValue>) -> bool {
    match v {
        None | Some(JsonValue::Null) => false,
        Some(JsonValue::Bool(b)) => *b,
        Some(JsonValue::Number(n)) => n.as_f64().map(|f| f != 0.0).unwrap_or(false),
        Some(JsonValue::String(s)) => !s.is_empty(),
        Some(JsonValue::Array(a)) => !a.is_empty(),
        Some(JsonValue::Object(o)) => !o.is_empty(),
    }
}

fn json_display(v: Option<&JsonValue>, default: &str) -> String {
    match v {
        None | Some(JsonValue::Null) => default.to_string(),
        Some(JsonValue::String(s)) => s.clone(),
        Some(JsonValue::Bool(b)) => if *b { "True".to_string() } else { "False".to_string() },
        Some(JsonValue::Number(n)) => n.to_string(),
        Some(other) => other.to_string(),
    }
}

fn status_field(st: Option<&AppStatusFull>) -> (String, String, JsonValue) {
    match st {
        Some(s) => (s.status.clone(), s.detail.clone(), s.extra.clone()),
        None => ("not_found".into(), "尚未扫描".into(), json!({})),
    }
}

impl Service {
    pub fn new(data_dir: PathBuf, home: String, web_index: PathBuf) -> Result<Self, String> {
        fs::create_dir_all(&data_dir).map_err(|e| format!("创建数据目录失败：{}", e))?;
        let store = Store::open(&data_dir.join("usage.db"))?;
        store.close();
        let config = load_config(&data_dir);
        Ok(Self {
            data_dir,
            home,
            web_index,
            refresh_lock: Mutex::new(()),
            config: RwLock::new(config),
            config_generation: AtomicU64::new(0),
            overview_cache: RwLock::new(HashMap::new()),
        })
    }

    fn db_path(&self) -> PathBuf {
        self.data_dir.join("usage.db")
    }

    fn clear_overview_cache(&self) {
        if let Ok(mut cache) = self.overview_cache.write() {
            cache.clear();
        }
    }

    fn include_free_models(&self) -> bool {
        self.config
            .read()
            .map(|c| c.include_free_models)
            .unwrap_or(true)
    }

    fn filter_free_events(&self, events: Vec<EventView>) -> Vec<EventView> {
        if self.include_free_models() {
            events
        } else {
            events
                .into_iter()
                .filter(|e| !is_free_model(&e.row.model))
                .collect()
        }
    }

    pub fn refresh(&self) -> Result<JsonValue, String> {
        let _guard = self.refresh_lock.lock().map_err(|_| "刷新锁异常".to_string())?;
        let result = scanner::run_scan(&self.data_dir, &self.home, false);
        if result.is_ok() {
            self.clear_overview_cache();
        }
        result
    }

    fn enrich(&self, events: Vec<EventRow>) -> Vec<EventView> {
        let cfg = self.config.read().map(|c| c.clone()).unwrap_or_else(|_| Config {
            version: 1,
            currency: "CNY".into(),
            usd_to_cny: 7.2,
            prices: BTreeMap::new(),
            price_snapshot_date: PRICE_SNAPSHOT_DATE.into(),
            codex_official_tokens: None,
            include_free_models: true,
        });
        let lookup = build_price_lookup(&cfg.prices);
        let fx = if cfg.usd_to_cny > 0.0 { cfg.usd_to_cny } else { 7.2 };
        events
            .into_iter()
            .map(|row| {
                let (cost, status) = cost_for_event(&row, &lookup, fx);
                let savings = cache_savings_for_event(&row, &lookup);
                EventView {
                    row,
                    cost_usd: cost,
                    cost_status: status,
                    cache_savings_usd: savings,
                }
            })
            .collect()
    }

    fn load_range(
        &self,
        store: &Store,
        range_key: &str,
        app: &str,
    ) -> Result<(Vec<EventView>, String, String, String), String> {
        if !RANGE_KEYS.contains(&range_key) {
            return Err("不支持的时间范围".into());
        }
        if app != "all" && !APP_IDS.contains(&app) {
            return Err("未知应用".into());
        }
        let today_d = today();
        let (start_opt, end, label) = range_bounds(range_key, today_d)?;
        let app_filter = if app == "all" { None } else { Some(app) };
        let (events, start) = if range_key == "all" {
            let rows = store
                .get_events(app_filter, None, None)
                .map_err(|e| format!("读取事件失败：{}", e))?;
            if rows.is_empty() {
                let today_s = date_str(today_d);
                (rows, today_s.clone())
            } else {
                let mut min_date = date_str(today_d);
                let mut max_date = date_str(today_d);
                for row in &rows {
                    if row.event_date < min_date {
                        min_date = row.event_date.clone();
                    }
                    if row.event_date > max_date {
                        max_date = row.event_date.clone();
                    }
                }
                (rows, min_date)
            }
        } else {
            let start = start_opt.unwrap_or_else(|| date_str(today_d));
            let rows = store
                .get_events(app_filter, Some(&start), Some(&end))
                .map_err(|e| format!("读取事件失败：{}", e))?;
            (rows, start)
        };
        let end_final = if range_key == "all" && !events.is_empty() {
            let today_s = date_str(today_d);
            let max_date = events
                .iter()
                .map(|e| e.event_date.clone())
                .max()
                .unwrap_or_else(|| today_s.clone());
            if max_date > today_s {
                max_date
            } else {
                today_s
            }
        } else {
            end
        };
        let start_final = if range_key == "all" && events.is_empty() {
            date_str(today_d)
        } else {
            start
        };
        let enriched = self.enrich(events);
        Ok((enriched, start_final, end_final, label))
    }

    // ------------------------------------------------------------------ overview
    pub fn get_overview(&self, range_key: &str, app: &str) -> Result<JsonValue, String> {
        self.get_overview_cached(range_key, app).map(|(value, _)| value)
    }

    /// 返回 `(overview, cache_hit)`；缓存键包含时间范围、应用、日期、配置代次与缓存库文件指纹，
    /// 刷新或保存设置后立即失效，避免跨天、改价或数据更新后复用旧汇总。
    pub fn get_overview_cached(
        &self,
        range_key: &str,
        app: &str,
    ) -> Result<(JsonValue, bool), String> {
        if !RANGE_KEYS.contains(&range_key) {
            return Err("不支持的时间范围".into());
        }
        if app != "all" && !APP_IDS.contains(&app) {
            return Err("未知应用".into());
        }
        let store = Store::open(&self.db_path())?;
        let today_d = today();
        let last_scan = store.get_meta("last_scan").unwrap_or_default();
        let scan_duration = store.get_meta("last_scan_duration_ms").unwrap_or_default();
        let event_count = store.event_count().unwrap_or(-1);
        let cfg_gen = self.config_generation.load(Ordering::Relaxed);
        let key = format!(
            "{}|{}|{}|{}|{}|{}|{}",
            range_key,
            app,
            date_str(today_d),
            last_scan,
            scan_duration,
            event_count,
            cfg_gen
        );
        if let Ok(cache) = self.overview_cache.read() {
            if let Some(mut hit) = cache.get(&key).cloned() {
                let now = now_ts();
                hit["generated_at"] = json!(now);
                if let Some(integrity) = hit.get_mut("integrity") {
                    if integrity.is_object() {
                        integrity["verified_at"] = json!(now);
                    }
                }
                return Ok((hit, true));
            }
        }
        let overview = self.compute_overview(&store, range_key, app, today_d)?;
        if let Ok(mut cache) = self.overview_cache.write() {
            if cache.len() >= 64 {
                cache.clear();
            }
            cache.insert(key, overview.clone());
        }
        Ok((overview, false))
    }

    fn compute_overview(
        &self,
        store: &Store,
        range_key: &str,
        app: &str,
        today_d: NaiveDate,
    ) -> Result<JsonValue, String> {
        let (raw_events, start, end, label) = self.load_range(&store, range_key, app)?;
        let include_free = self.include_free_models();
        let mut free_model_names: HashSet<String> = HashSet::new();
        let mut free_events = 0i64;
        let mut free_tokens = 0i64;
        let mut free_cost = 0.0f64;
        let mut app_free: HashMap<String, (HashSet<String>, i64, i64, f64)> = HashMap::new();
        for ev in &raw_events {
            if !is_free_model(&ev.row.model) {
                continue;
            }
            let aid = ev.row.app.clone();
            let model = if ev.row.model.is_empty() {
                "未知模型".to_string()
            } else {
                ev.row.model.clone()
            };
            free_model_names.insert(model.clone());
            free_events += 1;
            free_tokens += ev.row.total_tokens;
            if let Some(cost) = ev.cost_usd {
                free_cost += cost;
            }
            let bucket = app_free
                .entry(aid)
                .or_insert_with(|| (HashSet::new(), 0, 0, 0.0));
            bucket.0.insert(model);
            bucket.1 += 1;
            bucket.2 += ev.row.total_tokens;
            if let Some(cost) = ev.cost_usd {
                bucket.3 += cost;
            }
        }
        let events: Vec<EventView> = if include_free {
            raw_events
        } else {
            raw_events
                .into_iter()
                .filter(|e| !is_free_model(&e.row.model))
                .collect()
        };
        let selected_apps: Vec<&str> = if app == "all" {
            APP_IDS.to_vec()
        } else {
            vec![app]
        };
        let statuses = store.get_app_statuses();

        let mut totals = TokenTotals::default();
        let mut total_sessions: HashSet<String> = HashSet::new();
        let mut total_models: HashSet<String> = HashSet::new();
        let mut total_events = 0i64;
        let mut exact_tokens = 0i64;
        let mut aggregate_tokens = 0i64;

        let mut cost_known = 0.0f64;
        let mut cost_recorded = 0.0f64;
        let mut cost_estimated = 0.0f64;
        let mut cost_unknown_tokens = 0i64;
        let mut priced_tokens = 0i64;
        let mut recorded_tokens = 0i64;
        let mut estimated_tokens = 0i64;
        let mut cache_savings_usd = 0.0f64;

        let mut apps_data: HashMap<String, AppAgg> = HashMap::new();
        for aid in &selected_apps {
            apps_data.insert((*aid).to_string(), AppAgg::default());
        }
        let mut models_data: BTreeMap<String, ModelAgg> = BTreeMap::new();
        let mut daily_map: BTreeMap<String, DailyAgg> = BTreeMap::new();

        let d0 = NaiveDate::parse_from_str(&start, "%Y-%m-%d").unwrap_or(today_d);
        let mut d1 = NaiveDate::parse_from_str(&end, "%Y-%m-%d").unwrap_or(today_d);
        if d1 < d0 {
            d1 = d0;
        }
        let mut cursor = d0;
        while cursor <= d1 {
            let key = date_str(cursor);
            let mut app_tokens = BTreeMap::new();
            for aid in APP_IDS {
                app_tokens.insert(aid.to_string(), 0i64);
            }
            daily_map.insert(
                key.clone(),
                DailyAgg {
                    date: key,
                    total: 0,
                    calls: 0,
                    events: 0,
                    cost_usd: 0.0,
                    cost_unknown_tokens: 0,
                    app_tokens,
                },
            );
            cursor += Duration::days(1);
        }

        for ev in &events {
            let row = &ev.row;
            let aid = row.app.as_str();
            if !apps_data.contains_key(aid) {
                continue;
            }
            total_events += 1;
            let session_id = row.session_id.clone();
            total_sessions.insert(format!("{}:{}", aid, session_id));
            let model = if row.model.is_empty() {
                "未知模型".to_string()
            } else {
                row.model.clone()
            };
            total_models.insert(model.clone());
            let ev_total = row.total_tokens;
            if row.measurement == "aggregate" {
                aggregate_tokens += ev_total;
            } else {
                exact_tokens += ev_total;
            }

            totals.add_row(row);
            {
                let ad = apps_data.get_mut(aid).unwrap();
                ad.totals.add_row(row);
                ad.sessions.insert(session_id.clone());
                ad.models.insert(model.clone());
                ad.events += 1;
                ad.active_days.insert(row.event_date.clone());
                ad.first_date = Some(match &ad.first_date {
                    Some(existing) if existing.as_str() <= row.event_date.as_str() => existing.clone(),
                    _ => row.event_date.clone(),
                });
                ad.last_date = Some(match &ad.last_date {
                    Some(existing) if existing.as_str() >= row.event_date.as_str() => existing.clone(),
                    _ => row.event_date.clone(),
                });
            }

            let md = models_data.entry(model.clone()).or_insert_with(|| ModelAgg {
                totals: TokenTotals::default(),
                sessions: HashSet::new(),
                app_tokens: BTreeMap::new(),
                events: 0,
                first_date: row.event_date.clone(),
                last_date: row.event_date.clone(),
                cost_usd: 0.0,
                cost_recorded_usd: 0.0,
                cost_estimated_usd: 0.0,
                cost_unknown_tokens: 0,
                priced_tokens: 0,
                recorded_tokens: 0,
                estimated_tokens: 0,
                cache_savings_usd: 0.0,
            });
            md.totals.add_row(row);
            md.sessions.insert(session_id.clone());
            *md.app_tokens.entry(aid.to_string()).or_insert(0) += ev_total;
            md.events += 1;
            if row.event_date < md.first_date {
                md.first_date = row.event_date.clone();
            }
            if row.event_date > md.last_date {
                md.last_date = row.event_date.clone();
            }

            if ev.cache_savings_usd > 0.0 {
                cache_savings_usd += ev.cache_savings_usd;
                apps_data.get_mut(aid).unwrap().cache_savings_usd += ev.cache_savings_usd;
                md.cache_savings_usd += ev.cache_savings_usd;
            }

            match ev.cost_usd {
                None => {
                    cost_unknown_tokens += ev_total;
                    apps_data.get_mut(aid).unwrap().cost_unknown_tokens += ev_total;
                    md.cost_unknown_tokens += ev_total;
                }
                Some(cost_f) => {
                    cost_known += cost_f;
                    priced_tokens += ev_total;
                    {
                        let ad = apps_data.get_mut(aid).unwrap();
                        ad.cost_usd += cost_f;
                        ad.priced_tokens += ev_total;
                        if ev.cost_status == "recorded" {
                            cost_recorded += cost_f;
                            recorded_tokens += ev_total;
                            ad.cost_recorded_usd += cost_f;
                            ad.recorded_tokens += ev_total;
                        } else {
                            cost_estimated += cost_f;
                            estimated_tokens += ev_total;
                            ad.cost_estimated_usd += cost_f;
                            ad.estimated_tokens += ev_total;
                        }
                    }
                    md.cost_usd += cost_f;
                    md.priced_tokens += ev_total;
                    if ev.cost_status == "recorded" {
                        md.cost_recorded_usd += cost_f;
                        md.recorded_tokens += ev_total;
                    } else {
                        md.cost_estimated_usd += cost_f;
                        md.estimated_tokens += ev_total;
                    }
                }
            }

            if let Some(day) = daily_map.get_mut(&row.event_date) {
                day.total += ev_total;
                day.calls += row.calls;
                day.events += 1;
                if let Some(slot) = day.app_tokens.get_mut(aid) {
                    *slot += ev_total;
                }
                match ev.cost_usd {
                    Some(cost) => day.cost_usd += cost,
                    None => day.cost_unknown_tokens += ev_total,
                }
            }
        }

        let grand_total = totals.total_tokens;
        let mut apps_out: Vec<JsonValue> = Vec::new();
        for aid in &selected_apps {
            let ad = apps_data.get(*aid).unwrap();
            let meta = app_meta(aid);
            let st = statuses.get(*aid);
            let (status, status_detail, extra) = status_field(st);
            let source_path = match st {
                Some(s) if !s.source_path.is_empty() => s.source_path.clone(),
                _ => meta.default_path.to_string(),
            };
            let app_total = ad.totals.total_tokens;
            let share = if grand_total != 0 {
                app_total as f64 / grand_total as f64 * 100.0
            } else {
                0.0
            };
            let priced_share = if app_total != 0 {
                ad.priced_tokens as f64 / app_total as f64 * 100.0
            } else {
                0.0
            };
            apps_out.push(json!({
                "app": aid,
                "name": meta.name,
                "color": meta.color,
                "soft": meta.soft,
                "tagline": meta.tagline,
                "measurement": meta.measurement,
                "notes": meta.notes,
                "status": status,
                "status_detail": status_detail,
                "extra": extra,
                "source_path": source_path,
                "pretty_source_path": pretty_path(&source_path, &self.home),
                "total_tokens": app_total,
                "input_tokens": ad.totals.input_tokens,
                "cache_read_tokens": ad.totals.cache_read_tokens,
                "cache_write_tokens": ad.totals.cache_write_tokens,
                "cache_hit_rate_pct": if ad.totals.input_tokens + ad.totals.cache_read_tokens > 0 {
                    ad.totals.cache_read_tokens as f64 / (ad.totals.input_tokens + ad.totals.cache_read_tokens) as f64 * 100.0
                } else { 0.0 },
                "cache_savings_usd": ad.cache_savings_usd,
                "output_tokens": ad.totals.output_tokens,
                "reasoning_tokens": ad.totals.reasoning_tokens,
                "unknown_tokens": ad.totals.unknown_tokens,
                "calls": ad.totals.calls,
                "events": ad.events,
                "free_models": app_free.get(*aid).map(|b| b.0.len()).unwrap_or(0),
                "free_events": app_free.get(*aid).map(|b| b.1).unwrap_or(0),
                "free_tokens": app_free.get(*aid).map(|b| b.2).unwrap_or(0),
                "free_cost_usd": app_free.get(*aid).map(|b| b.3).unwrap_or(0.0),
                "sessions": ad.sessions.len(),
                "models": ad.models.len(),
                "days": ad.active_days.len(),
                "first_date": ad.first_date,
                "last_date": ad.last_date,
                "share": share,
                "cost_usd": ad.cost_usd,
                "cost_recorded_usd": ad.cost_recorded_usd,
                "cost_estimated_usd": ad.cost_estimated_usd,
                "cost_unknown_tokens": ad.cost_unknown_tokens,
                "priced_tokens": ad.priced_tokens,
                "priced_share": priced_share,
                "cost_status": cost_status(ad.priced_tokens, ad.cost_unknown_tokens, ad.recorded_tokens, ad.estimated_tokens),
                "retained_history": (status == "error" || status == "not_found") && ad.events > 0,
            }));
        }

        let mut models_out: Vec<JsonValue> = Vec::new();
        for (model, md) in &models_data {
            let m_total = md.totals.total_tokens;
            let mut app_tokens_map = Map::new();
            for (aid, tokens) in &md.app_tokens {
                app_tokens_map.insert(aid.clone(), json!(tokens));
            }
            let apps_list: Vec<&str> = APP_IDS
                .iter()
                .filter(|a| md.app_tokens.contains_key(**a))
                .copied()
                .collect();
            let share = if grand_total != 0 {
                m_total as f64 / grand_total as f64 * 100.0
            } else {
                0.0
            };
            let priced_share = if m_total != 0 {
                md.priced_tokens as f64 / m_total as f64 * 100.0
            } else {
                0.0
            };
            let cost_share = if cost_known > 0.0 {
                md.cost_usd / cost_known * 100.0
            } else {
                0.0
            };
            let avg = if md.priced_tokens > 0 {
                Some(md.cost_usd / md.priced_tokens as f64 * 1_000_000.0)
            } else {
                None
            };
            models_out.push(json!({
                "model": model,
                "is_free": is_free_model(model),
                "total_tokens": m_total,
                "input_tokens": md.totals.input_tokens,
                "cache_read_tokens": md.totals.cache_read_tokens,
                "cache_write_tokens": md.totals.cache_write_tokens,
                "output_tokens": md.totals.output_tokens,
                "reasoning_tokens": md.totals.reasoning_tokens,
                "unknown_tokens": md.totals.unknown_tokens,
                "calls": md.totals.calls,
                "events": md.events,
                "sessions": md.sessions.len(),
                "apps": apps_list,
                "app_tokens": JsonValue::Object(app_tokens_map),
                "share": share,
                "first_date": md.first_date,
                "last_date": md.last_date,
                "cost_usd": md.cost_usd,
                "cost_recorded_usd": md.cost_recorded_usd,
                "cost_estimated_usd": md.cost_estimated_usd,
                "cache_savings_usd": md.cache_savings_usd,
                "cost_unknown_tokens": md.cost_unknown_tokens,
                "priced_tokens": md.priced_tokens,
                "priced_share": priced_share,
                "cost_share": cost_share,
                "avg_usd_per_million": avg,
                "cost_status": cost_status(md.priced_tokens, md.cost_unknown_tokens, md.recorded_tokens, md.estimated_tokens),
            }));
        }
        models_out.sort_by(|a, b| {
            let ta = a["total_tokens"].as_i64().unwrap_or(0);
            let tb = b["total_tokens"].as_i64().unwrap_or(0);
            tb.cmp(&ta).then_with(|| {
                let ma = a["model"].as_str().unwrap_or("").to_lowercase();
                let mb = b["model"].as_str().unwrap_or("").to_lowercase();
                ma.cmp(&mb)
            })
        });

        let mut daily: Vec<JsonValue> = Vec::new();
        let mut active_days = 0i64;
        let mut peak_date: Option<String> = None;
        let mut peak_total: i64 = 0;
        for day in daily_map.values() {
            if day.total > 0 {
                active_days += 1;
            }
            if day.total > peak_total {
                peak_total = day.total;
                peak_date = Some(day.date.clone());
            }
            daily.push(json!({
                "date": day.date,
                "total": day.total,
                "calls": day.calls,
                "events": day.events,
                "cost_usd": day.cost_usd,
                "cost_unknown_tokens": day.cost_unknown_tokens,
                "opencode": day.app_tokens.get("opencode").copied().unwrap_or(0),
                "codex": day.app_tokens.get("codex").copied().unwrap_or(0),
                "workbuddy": day.app_tokens.get("workbuddy").copied().unwrap_or(0),
                "cherrystudio": day.app_tokens.get("cherrystudio").copied().unwrap_or(0),
                "traework": day.app_tokens.get("traework").copied().unwrap_or(0),
                "claudecode": day.app_tokens.get("claudecode").copied().unwrap_or(0),
                "cline": day.app_tokens.get("cline").copied().unwrap_or(0),
            }));
        }
        let peak_day = if peak_total > 0 {
            json!({"date": peak_date, "tokens": peak_total})
        } else {
            json!({"date": null, "tokens": 0})
        };

        let active_all: HashSet<String> = if range_key == "all" {
            events
                .iter()
                .filter(|e| e.row.total_tokens > 0)
                .map(|e| e.row.event_date.clone())
                .collect()
        } else {
            let app_filter = if app == "all" { None } else { Some(app) };
            store
                .get_events(app_filter, None, None)
                .unwrap_or_default()
                .into_iter()
                .filter(|e| e.total_tokens > 0 && (include_free || !is_free_model(&e.model)))
                .map(|e| e.event_date)
                .collect()
        };
        let (streak_current, streak_longest) = streaks(&active_all, today_d);

        let avg_per_active_day = if active_days > 0 {
            grand_total as f64 / active_days as f64
        } else {
            0.0
        };
        let avg_per_session = if !total_sessions.is_empty() {
            grand_total as f64 / total_sessions.len() as f64
        } else {
            0.0
        };
        let priced_tokens_share = if grand_total != 0 {
            priced_tokens as f64 / grand_total as f64 * 100.0
        } else {
            0.0
        };
        let avg_usd_per_million = if priced_tokens > 0 {
            Some(cost_known / priced_tokens as f64 * 1_000_000.0)
        } else {
            None
        };
        let summary = json!({
            "total_tokens": grand_total,
            "input_tokens": totals.input_tokens,
            "cache_read_tokens": totals.cache_read_tokens,
            "cache_write_tokens": totals.cache_write_tokens,
            "cache_hit_rate_pct": if totals.input_tokens + totals.cache_read_tokens > 0 {
                totals.cache_read_tokens as f64 / (totals.input_tokens + totals.cache_read_tokens) as f64 * 100.0
            } else { 0.0 },
            "cache_savings_usd": cache_savings_usd,
            "output_tokens": totals.output_tokens,
            "reasoning_tokens": totals.reasoning_tokens,
            "unknown_tokens": totals.unknown_tokens,
            "calls": totals.calls,
            "events": total_events,
            "sessions": total_sessions.len(),
            "models": total_models.len(),
            "apps_used": selected_apps.iter().filter(|aid| apps_data.get(**aid).map(|a| a.totals.total_tokens > 0).unwrap_or(false)).count(),
            "active_days": active_days,
            "streak_current": streak_current,
            "streak_longest": streak_longest,
            "avg_per_active_day": avg_per_active_day,
            "avg_per_session": avg_per_session,
            "peak_day": peak_day,
            "exact_tokens": exact_tokens,
            "aggregate_tokens": aggregate_tokens,
            "cost_total_usd": cost_known,
            "cost_recorded_usd": cost_recorded,
            "cost_estimated_usd": cost_estimated,
            "cost_unknown_tokens": cost_unknown_tokens,
            "priced_tokens": priced_tokens,
            "priced_tokens_share": priced_tokens_share,
            "cost_coverage_pct": priced_tokens_share,
            "cost_status": cost_status(priced_tokens, cost_unknown_tokens, recorded_tokens, estimated_tokens),
            "unpriced_models": models_out.iter().filter(|m| m["cost_unknown_tokens"].as_i64().unwrap_or(0) > 0).count(),
            "avg_usd_per_million": avg_usd_per_million,
            "cost_is_reference": true,
            "cost_basis": "api_list_price_reference",
            "free_included": include_free,
            "free_models": free_model_names.len(),
            "free_events": free_events,
            "free_tokens": free_tokens,
            "free_cost_usd": free_cost,
            "free_policy_notice": FREE_MODEL_POLICY_NOTICE,
        });

        let mut subscription_apps: Vec<JsonValue> = Vec::new();
        for aid in &selected_apps {
            if *aid != "codex" {
                continue;
            }
            if let Some(st) = statuses.get(*aid) {
                if let Some(extra) = st.extra.as_object() {
                    if let Some(plan) = extra.get("plan_type").and_then(|v| v.as_str()) {
                        let plan_type = plan.trim().to_lowercase();
                        if !plan_type.is_empty() {
                            let plan_label = extra
                                .get("plan_label")
                                .and_then(|v| v.as_str())
                                .filter(|s| !s.is_empty())
                                .unwrap_or(&plan_type);
                            subscription_apps.push(json!({
                                "app": aid,
                                "name": app_meta(aid).name,
                                "plan_type": plan_type,
                                "plan_label": plan_label,
                            }));
                        }
                    }
                }
            }
        }
        let billing = json!({
            "cost_is_reference": true,
            "cost_basis": "api_list_price_reference",
            "is_official_bill": false,
            "label": BILLING_REFERENCE_LABEL,
            "notice": BILLING_REFERENCE_NOTICE,
            "subscription_apps": subscription_apps,
        });

        let mut quality: Vec<JsonValue> = Vec::new();
        for aid in &selected_apps {
            let meta = app_meta(aid);
            let st = statuses.get(*aid);
            let (status, status_detail, extra) = status_field(st);
            let mut notes: Vec<String> = meta.notes.iter().map(|s| s.to_string()).collect();
            let extra_obj = extra.as_object();
            if *aid == "codex" && extra_obj.map(|o| !o.is_empty()).unwrap_or(false) {
                let obj = extra_obj.unwrap();
                let threads_with_usage = json_display(obj.get("threads_with_usage"), "—");
                let threads_total = json_display(obj.get("threads_total"), "—");
                let auto_threads = json_display(obj.get("auto_threads"), "0");
                notes.insert(
                    0,
                    format!(
                        "{} 个有用量线程（共 {} 个），其中 {} 个为自动审查或子代理线程。",
                        threads_with_usage, threads_total, auto_threads
                    ),
                );
                if let Some(plan) = obj.get("plan_type").filter(|v| json_truthy(Some(v))) {
                    let plan_type = json_display(Some(plan), "");
                    let plan_label = match obj.get("plan_label") {
                        Some(JsonValue::String(s)) if !s.is_empty() => s.clone(),
                        _ => plan_type,
                    };
                    notes.insert(
                        1,
                        format!(
                            "本地 rollout 限流记录显示套餐：{}（订阅制）。下方费用是按 API 标价折算的参考值，不是官方账单；套餐内实际按官方额度/月费计。",
                            plan_label
                        ),
                    );
                }
            }
            if *aid == "workbuddy" && extra_obj.map(|o| !o.is_empty()).unwrap_or(false) {
                let obj = extra_obj.unwrap();
                if json_truthy(obj.get("duplicates_merged")) {
                    notes.push(format!(
                        "最近一次扫描合并了 {} 条重复记录。",
                        json_display(obj.get("duplicates_merged"), "0")
                    ));
                }
                if json_truthy(obj.get("files_cached")) && !json_truthy(obj.get("files_changed")) {
                    notes.push("源文件无变化，本次直接复用本地缓存。".into());
                }
            }
            if *aid == "cherrystudio" && extra_obj.map(|o| json_truthy(o.get("schema_ok"))).unwrap_or(false) {
                let obj = extra_obj.unwrap();
                notes.insert(
                    0,
                    format!(
                        "最近一次扫描读取 {} 行 ai_usage_record，其中 {} 行带原始费用、{} 行无原始费用（按单价表估算），{} 行为历史汇总行。",
                        json_display(obj.get("rows_selected"), "0"),
                        json_display(obj.get("recorded_cost_rows"), "0"),
                        json_display(obj.get("unpriced_rows"), "0"),
                        json_display(obj.get("legacy_rows"), "0"),
                    ),
                );
                if json_truthy(obj.get("cache_overflow_rows")) {
                    notes.push(format!(
                        "{} 条记录的缓存计数超过输入总量，已按 input 截断拆分。",
                        json_display(obj.get("cache_overflow_rows"), "0")
                    ));
                }
            }
            if *aid == "traework" && status == "locked" {
                notes.insert(0, "仅做文件头探测：0 次数据库查询、0 次联网、0 次进程内存读取。".into());
            }
            quality.push(json!({
                "app": aid,
                "name": meta.name,
                "color": meta.color,
                "measurement": meta.measurement,
                "mode_label": mode_label(meta.measurement),
                "status": status,
                "status_detail": status_detail,
                "notes": notes,
                "extra": extra,
            }));
        }

        // 计算与读取链路自检
        let audit = store.integrity()?;
        let mut mismatch_rows = 0i64;
        let mut negative_rows = 0i64;
        let mut reasoning_bad_rows = 0i64;
        for aid in &selected_apps {
            if let Some(a) = audit.apps.get(*aid) {
                mismatch_rows += a.mismatch_rows;
                negative_rows += a.negative_rows;
                reasoning_bad_rows += a.reasoning_gt_output_rows;
            }
        }
        let structure_total = totals.input_tokens
            + totals.cache_read_tokens
            + totals.cache_write_tokens
            + totals.output_tokens
            + totals.unknown_tokens;
        let apps_sum: i64 = apps_out.iter().map(|a| a["total_tokens"].as_i64().unwrap_or(0)).sum();
        let models_sum: i64 = models_out.iter().map(|m| m["total_tokens"].as_i64().unwrap_or(0)).sum();
        let daily_sum: i64 = daily.iter().map(|d| d["total"].as_i64().unwrap_or(0)).sum();
        let cost_partition = priced_tokens + cost_unknown_tokens;
        let checks = vec![
            json!({
                "id": "row_math",
                "label": "逐条分项和 = 单条总量",
                "ok": mismatch_rows == 0 && negative_rows == 0 && reasoning_bad_rows == 0,
                "detail": format!("不一致 {} 行 · 负数 {} 行 · 推理超输出 {} 行", mismatch_rows, negative_rows, reasoning_bad_rows),
            }),
            json!({
                "id": "structure",
                "label": "结构分项和 = 总 Token",
                "ok": structure_total == grand_total,
                "detail": format!("{} vs {}", fmt_thousands(structure_total), fmt_thousands(grand_total)),
            }),
            json!({
                "id": "apps",
                "label": "应用合计 = 总 Token",
                "ok": apps_sum == grand_total,
                "detail": format!("{} vs {}", fmt_thousands(apps_sum), fmt_thousands(grand_total)),
            }),
            json!({
                "id": "models",
                "label": "模型合计 = 总 Token",
                "ok": models_sum == grand_total,
                "detail": format!("{} vs {}", fmt_thousands(models_sum), fmt_thousands(grand_total)),
            }),
            json!({
                "id": "daily",
                "label": "每日趋势合计 = 总 Token",
                "ok": daily_sum == grand_total,
                "detail": format!("{} vs {}", fmt_thousands(daily_sum), fmt_thousands(grand_total)),
            }),
            json!({
                "id": "cost",
                "label": "已定价 + 未定价 = 总 Token",
                "ok": cost_partition == grand_total,
                "detail": format!("{} + {} = {}", fmt_thousands(priced_tokens), fmt_thousands(cost_unknown_tokens), fmt_thousands(cost_partition)),
            }),
        ];
        let mut sources: Vec<JsonValue> = Vec::new();
        for aid in &selected_apps {
            let meta = app_meta(aid);
            let st = statuses.get(*aid);
            let (status, detail, _) = status_field(st);
            let raw_path = match st {
                Some(s) if !s.source_path.is_empty() => s.source_path.clone(),
                _ => meta.default_path.to_string(),
            };
            let expanded = expand_tilde(&raw_path, &self.home);
            let exists = Path::new(&expanded).exists();
            let records = st.map(|s| s.records).unwrap_or(0);
            let total_tokens = st.map(|s| s.total_tokens).unwrap_or(0);
            let updated_at = st.map(|s| s.updated_at);
            sources.push(json!({
                "app": aid,
                "name": meta.name,
                "status": status,
                "source_path": raw_path,
                "pretty_source_path": pretty_path(&raw_path, &self.home),
                "exists": exists,
                "records": records,
                "total_tokens": total_tokens,
                "read_only": true,
                "measurement": meta.measurement,
                "detail": detail,
                "updated_at": updated_at,
            }));
        }
        let ok_all = checks.iter().all(|c| c["ok"].as_bool().unwrap_or(false));
        let integrity = json!({
            "ok": ok_all,
            "checks": checks,
            "sources": sources,
            "row_mismatch_rows": mismatch_rows,
            "negative_rows": negative_rows,
            "reasoning_gt_output_rows": reasoning_bad_rows,
            "verified_at": now_ts(),
        });

        let last_scan = store
            .get_meta("last_scan")
            .and_then(|s| s.parse::<i64>().ok());
        let range_days = daily.len();
        Ok(json!({
            "generated_at": now_ts(),
            "last_scan": last_scan,
            "range": {"key": range_key, "label": label, "start": start, "end": end, "days": range_days},
            "app_filter": app,
            "summary": summary,
            "billing": billing,
            "free_policy": {
                "included": include_free,
                "label": if include_free { "Free 模型计入统计" } else { "Free 模型不计入统计" },
                "notice": FREE_MODEL_POLICY_NOTICE,
                "models": free_model_names.len(),
                "events": free_events,
                "tokens": free_tokens,
                "cost_usd": free_cost,
            },
            "daily": daily,
            "apps": apps_out,
            "models": models_out,
            "quality": quality,
            "integrity": integrity,
        }))
    }

    // ------------------------------------------------------------------ sessions
    pub fn get_sessions(&self, range_key: &str, app: &str, limit: i64, offset: i64) -> Result<JsonValue, String> {
        let limit = limit.clamp(1, 1000);
        let offset = offset.max(0);
        let store = Store::open(&self.db_path())?;
        let (events, start, end, label) = self.load_range(&store, range_key, app)?;
        let events = self.filter_free_events(events);
        let mut groups: HashMap<(String, String), SessionAgg> = HashMap::new();
        let mut order: Vec<(String, String)> = Vec::new();
        for ev in &events {
            let row = &ev.row;
            let key = (row.app.clone(), row.session_id.clone());
            if !groups.contains_key(&key) {
                order.push(key.clone());
                groups.insert(
                    key.clone(),
                    SessionAgg {
                        app: row.app.clone(),
                        session_id: row.session_id.clone(),
                        projects: OrderedCounter::default(),
                        first_ts: row.ts,
                        last_ts: row.ts,
                        totals: TokenTotals::default(),
                        models: HashMap::new(),
                        events: 0,
                        measurements: HashSet::new(),
                        cost_usd: 0.0,
                        cost_recorded_usd: 0.0,
                        cost_estimated_usd: 0.0,
                        cost_unknown_tokens: 0,
                        priced_tokens: 0,
                        recorded_tokens: 0,
                        estimated_tokens: 0,
                    },
                );
            }
            let g = groups.get_mut(&key).unwrap();
            g.first_ts = g.first_ts.min(row.ts);
            g.last_ts = g.last_ts.max(row.ts);
            g.events += 1;
            g.measurements.insert(if row.measurement.is_empty() {
                "exact".to_string()
            } else {
                row.measurement.clone()
            });
            if let Some(project) = row.project.as_ref().filter(|p| !p.is_empty()) {
                g.projects.add(project);
            }
            let model = if row.model.is_empty() {
                "未知模型".to_string()
            } else {
                row.model.clone()
            };
            let ev_total = row.total_tokens;
            *g.models.entry(model).or_insert(0) += ev_total;
            g.totals.add_row(row);
            match ev.cost_usd {
                None => g.cost_unknown_tokens += ev_total,
                Some(cost_f) => {
                    g.cost_usd += cost_f;
                    g.priced_tokens += ev_total;
                    if ev.cost_status == "recorded" {
                        g.cost_recorded_usd += cost_f;
                        g.recorded_tokens += ev_total;
                    } else {
                        g.cost_estimated_usd += cost_f;
                        g.estimated_tokens += ev_total;
                    }
                }
            }
        }

        let mut sessions: Vec<JsonValue> = Vec::new();
        for key in &order {
            let g = groups.get(key).unwrap();
            let mut model_pairs: Vec<(String, i64)> = g.models.iter().map(|(k, v)| (k.clone(), *v)).collect();
            model_pairs.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.to_lowercase().cmp(&b.0.to_lowercase())));
            let models_sorted: Vec<String> = model_pairs.iter().map(|(k, _)| k.clone()).collect();
            let primary_model = models_sorted
                .first()
                .cloned()
                .unwrap_or_else(|| "未知模型".to_string());
            let project = g.projects.most_common();
            let measurement = if g.measurements.len() == 1 && g.measurements.contains("aggregate") {
                "aggregate"
            } else if g.measurements.len() == 1 && g.measurements.contains("exact") {
                "exact"
            } else {
                "mixed"
            };
            let meta = app_meta(&g.app);
            sessions.push(json!({
                "app": g.app,
                "name": meta.name,
                "session_id": g.session_id,
                "project": project,
                "first_ts": g.first_ts,
                "last_ts": g.last_ts,
                "models": models_sorted,
                "primary_model": primary_model,
                "total_tokens": g.totals.total_tokens,
                "input_tokens": g.totals.input_tokens,
                "cache_read_tokens": g.totals.cache_read_tokens,
                "cache_write_tokens": g.totals.cache_write_tokens,
                "output_tokens": g.totals.output_tokens,
                "unknown_tokens": g.totals.unknown_tokens,
                "calls": g.totals.calls,
                "events": g.events,
                "measurement": measurement,
                "cost_usd": g.cost_usd,
                "cost_recorded_usd": g.cost_recorded_usd,
                "cost_estimated_usd": g.cost_estimated_usd,
                "cost_unknown_tokens": g.cost_unknown_tokens,
                "priced_tokens": g.priced_tokens,
                "cost_status": cost_status(g.priced_tokens, g.cost_unknown_tokens, g.recorded_tokens, g.estimated_tokens),
            }));
        }
        sessions.sort_by(|a, b| {
            let la = a["last_ts"].as_i64().unwrap_or(0);
            let lb = b["last_ts"].as_i64().unwrap_or(0);
            let ta = a["total_tokens"].as_i64().unwrap_or(0);
            let tb = b["total_tokens"].as_i64().unwrap_or(0);
            lb.cmp(&la)
                .then_with(|| tb.cmp(&ta))
                .then_with(|| a["app"].as_str().unwrap_or("").cmp(b["app"].as_str().unwrap_or("")))
                .then_with(|| a["session_id"].as_str().unwrap_or("").cmp(b["session_id"].as_str().unwrap_or("")))
        });
        let total = sessions.len() as i64;
        let start_idx = offset.min(total) as usize;
        let end_idx = (offset + limit).min(total) as usize;
        let page: Vec<JsonValue> = sessions[start_idx..end_idx].to_vec();
        Ok(json!({
            "range": {"key": range_key, "label": label, "start": start, "end": end},
            "app_filter": app,
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": page,
        }))
    }

    // ------------------------------------------------------------------ meta
    pub fn get_meta(&self) -> Result<JsonValue, String> {
        let store = Store::open(&self.db_path())?;
        let statuses = store.get_app_statuses();
        let mut apps: Vec<JsonValue> = Vec::new();
        for aid in APP_IDS {
            let meta = app_meta(aid);
            let st = statuses.get(aid);
            let (status, detail, extra) = status_field(st);
            let source_path = match st {
                Some(s) if !s.source_path.is_empty() => s.source_path.clone(),
                _ => meta.default_path.to_string(),
            };
            apps.push(json!({
                "app": aid,
                "name": meta.name,
                "color": meta.color,
                "soft": meta.soft,
                "tagline": meta.tagline,
                "measurement": meta.measurement,
                "mode_label": mode_label(meta.measurement),
                "notes": meta.notes,
                "default_path": meta.default_path,
                "source_path": source_path,
                "pretty_source_path": pretty_path(&source_path, &self.home),
                "status": status,
                "detail": detail,
                "records": st.map(|s| s.records).unwrap_or(0),
                "total_tokens": st.map(|s| s.total_tokens).unwrap_or(0),
                "sessions": st.map(|s| s.sessions).unwrap_or(0),
                "models": st.map(|s| s.models).unwrap_or(0),
                "first_date": st.and_then(|s| s.first_date.clone()),
                "last_date": st.and_then(|s| s.last_date.clone()),
                "extra": extra,
                "updated_at": st.map(|s| s.updated_at),
            }));
        }

        let cfg = self.config.read().map_err(|_| "读取配置失败".to_string())?.clone();
        let price_lookup = build_price_lookup(&cfg.prices);
        let mut pricing_rows: Vec<JsonValue> = Vec::new();
        for row in store.model_totals()? {
            let is_free = is_free_model(&row.model);
            let entry = effective_model_entry(&row.model, &price_lookup);
            let mut price = Map::new();
            for field in PRICE_FIELDS {
                price.insert(
                    field.to_string(),
                    match entry.as_ref().and_then(|e| e.get(field)) {
                        Some(v) => json!(v),
                        None => JsonValue::Null,
                    },
                );
            }
            pricing_rows.push(json!({
                "model": row.model,
                "is_free": is_free,
                "total_tokens": row.total_tokens,
                "events": row.events,
                "calls": row.calls,
                "apps": row.apps,
                "has_price": entry.is_some(),
                "price": JsonValue::Object(price),
            }));
        }

        let last_scan = store.get_meta("last_scan").and_then(|s| s.parse::<i64>().ok());
        let duration = store.get_meta("last_scan_duration_ms").and_then(|s| s.parse::<i64>().ok());
        let mut db_size = 0i64;
        for name in ["usage.db", "usage.db-wal"] {
            if let Ok(md) = fs::metadata(self.data_dir.join(name)) {
                db_size += md.len() as i64;
            }
        }
        let event_count = store.event_count()?;

        let price_fields: Vec<JsonValue> = PRICE_FIELDS
            .iter()
            .map(|k| json!({"key": k, "label": price_field_label(k)}))
            .collect();
        let ranges = vec![
            json!({"key": "all", "label": "全部"}),
            json!({"key": "90d", "label": "90 天"}),
            json!({"key": "30d", "label": "30 天"}),
            json!({"key": "7d", "label": "7 天"}),
            json!({"key": "today", "label": "今天"}),
        ];
        let safety = vec![
            "只读本地日志与数据库，不写入 OpenCode、Codex、WorkBuddy、Cherry Studio、Claude Code、Cline 系或 TraeWork CN 目录。",
            "不读取 auth.json、Cookie、Local Storage、api_key_*、Cherry Studio 凭据或任何登录凭据。",
            "不调用厂商接口，不查询在线额度，不挂代理，不注入 Hook。",
            "只提取 Token、模型、时间、会话 ID、来源/项目名与费用字段；Claude Code 只读取 message.usage，Cline 系只读取 api_req_started 的 Token/费用白名单数值；不提取、不保存、不展示提示词和回复正文。",
            "TraeWork CN 本地数据库为加密格式：不读取进程内存、不提取密钥、不破解数据库，仅做文件头探测并安全跳过。",
            "费用列是公开 API 标价参考值，不是官方账单；订阅套餐以月费和官方额度为准。",
            "服务只监听 127.0.0.1，页面不加载任何外部 CDN、字体或脚本。",
        ];
        Ok(json!({
            "app": "token-ledger",
            "version": VERSION,
            "billing": {
                "cost_is_reference": true,
                "cost_basis": "api_list_price_reference",
                "is_official_bill": false,
                "label": BILLING_REFERENCE_LABEL,
                "notice": BILLING_REFERENCE_NOTICE,
            },
            "generated_at": now_ts(),
            "last_scan": last_scan,
            "last_scan_duration_ms": duration,
            "event_count": event_count,
            "cache_db_bytes": db_size,
            "apps": apps,
            "config": {
                "currency": cfg.currency,
                "usd_to_cny": cfg.usd_to_cny,
                "prices": prices_to_json(&cfg.prices),
                "price_snapshot_date": cfg.price_snapshot_date,
                "codex_official_tokens": cfg.codex_official_tokens,
                "include_free_models": cfg.include_free_models,
            },
            "price_fields": price_fields,
            "pricing_rows": pricing_rows,
            "price_snapshot": builtin_price_meta(),
            "free_policy": {
                "included": cfg.include_free_models,
                "label": if cfg.include_free_models { "Free 模型计入统计" } else { "Free 模型不计入统计" },
                "notice": FREE_MODEL_POLICY_NOTICE,
            },
            "ranges": ranges,
            "safety": safety,
        }))
    }

    pub fn save_settings(&self, payload: &JsonValue) -> Result<JsonValue, String> {
        let mut cfg = self.config.write().map_err(|_| "配置锁异常".to_string())?;
        let next = save_config(&self.data_dir, payload, &cfg)?;
        *cfg = next;
        self.config_generation.fetch_add(1, Ordering::Relaxed);
        drop(cfg);
        self.clear_overview_cache();
        let cfg = self.config.read().map_err(|_| "配置锁异常".to_string())?;
        Ok(config_public_json(&cfg))
    }

    // ------------------------------------------------------------------ exports
    fn csv_escape(field: &str) -> String {
        if field.contains(',') || field.contains('"') || field.contains('\n') || field.contains('\r') {
            format!("\"{}\"", field.replace('"', "\"\""))
        } else {
            field.to_string()
        }
    }

    fn csv_text(headers: &[&str], rows: &[Vec<String>]) -> String {
        let mut out = String::from("\u{feff}");
        out.push_str(&headers.iter().map(|h| Self::csv_escape(h)).collect::<Vec<_>>().join(","));
        out.push('\n');
        for row in rows {
            out.push_str(&row.iter().map(|f| Self::csv_escape(f)).collect::<Vec<_>>().join(","));
            out.push('\n');
        }
        out
    }

    fn cost_columns(ev: &EventView) -> (String, String, String, String, String) {
        let status = ev.cost_status;
        let currency = ev
            .row
            .native_cost_currency
            .as_deref()
            .unwrap_or("USD")
            .to_uppercase();
        match ev.cost_usd {
            None => (String::new(), String::new(), String::new(), String::new(), cost_status_label(status).into()),
            Some(cost) => {
                if status == "recorded" {
                    (
                        rounded_str(ev.row.native_cost.unwrap_or(0.0), 8),
                        currency,
                        String::new(),
                        rounded_str(cost, 8),
                        cost_status_label(status).into(),
                    )
                } else {
                    (
                        String::new(),
                        String::new(),
                        rounded_str(cost, 8),
                        rounded_str(cost, 8),
                        cost_status_label(status).into(),
                    )
                }
            }
        }
    }

    pub fn export_snapshot(&self, range_key: &str, app: &str) -> Result<String, String> {
        let overview = self.get_overview(range_key, app)?;
        let sessions = self.get_sessions(range_key, app, 500, 0)?;
        let cfg = self.config.read().map_err(|_| "读取配置失败".to_string())?.clone();
        let exported_at = Local::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, false);
        let payload = json!({
            "exported_at": exported_at,
            "app": "token-ledger",
            "version": VERSION,
            "range": overview["range"],
            "app_filter": app,
            "config": {
                "currency": cfg.currency,
                "usd_to_cny": cfg.usd_to_cny,
                "price_snapshot_date": cfg.price_snapshot_date,
                "prices": prices_to_json(&cfg.prices),
                "codex_official_tokens": cfg.codex_official_tokens,
                "include_free_models": cfg.include_free_models,
            },
            "summary": overview["summary"],
            "daily": overview["daily"],
            "apps": overview["apps"],
            "models": overview["models"],
            "quality": overview["quality"],
            "integrity": overview["integrity"],
            "sessions_total": sessions["total"],
            "sessions_top": sessions["items"],
        });
        serde_json::to_string_pretty(&payload).map_err(|e| e.to_string())
    }

    pub fn export_data(
        &self,
        fmt: &str,
        kind: &str,
        range_key: &str,
        app: &str,
    ) -> Result<(String, String, String), String> {
        let fmt = fmt.to_lowercase();
        let kind = kind.to_lowercase();
        if fmt != "csv" && fmt != "json" {
            return Err("导出格式只支持 csv 或 json".into());
        }
        let today_s = date_str(today());
        if fmt == "json" {
            let content = self.export_snapshot(range_key, app)?;
            let filename = format!("token-ledger-snapshot-{}-{}-{}.json", range_key, app, today_s);
            return Ok(("application/json; charset=utf-8".into(), content, filename));
        }

        let store = Store::open(&self.db_path())?;
        match kind.as_str() {
            "events" => {
                let (events, _, _, _) = self.load_range(&store, range_key, app)?;
                let events = self.filter_free_events(events);
                let headers = [
                    "日期", "时间", "应用", "模型", "提供商", "项目", "会话ID",
                    "输入_未缓存Token", "缓存读取Token", "缓存写入Token", "输出Token", "其中推理Token",
                    "未拆分Token", "总Token", "调用或记录", "口径", "费用状态",
                    "费用USD", "原始记录费用", "原始费用币种", "估算费用USD",
                ];
                let mut rows: Vec<Vec<String>> = Vec::new();
                for ev in &events {
                    let (native_c, native_cur, est_c, cost_c, label) = Self::cost_columns(ev);
                    let r = &ev.row;
                    let meta = app_meta(&r.app);
                    rows.push(vec![
                        r.event_date.clone(),
                        fmt_ts(r.ts),
                        meta.name.to_string(),
                        r.model.clone(),
                        r.provider.clone().unwrap_or_default(),
                        r.project.clone().unwrap_or_default(),
                        r.session_id.clone(),
                        r.input_tokens.to_string(),
                        r.cache_read_tokens.to_string(),
                        r.cache_write_tokens.to_string(),
                        r.output_tokens.to_string(),
                        r.reasoning_tokens.to_string(),
                        r.unknown_tokens.to_string(),
                        r.total_tokens.to_string(),
                        r.calls.to_string(),
                        if r.measurement == "exact" {
                            "逐条精确".to_string()
                        } else {
                            mode_label(&r.measurement).to_string()
                        },
                        label,
                        cost_c,
                        native_c,
                        native_cur,
                        est_c,
                    ]);
                }
                let filename = format!("token-ledger-events-{}-{}-{}.csv", range_key, app, today_s);
                Ok(("text/csv; charset=utf-8".into(), Self::csv_text(&headers, &rows), filename))
            }
            "daily" => {
                let overview = self.get_overview(range_key, app)?;
                let mut headers: Vec<&str> = vec!["日期", "总Token"];
                let app_names: Vec<&str> = APP_IDS.iter().map(|a| app_meta(a).name).collect();
                headers.extend(app_names.iter().copied());
                headers.extend(["调用或记录", "记录数", "已知费用USD", "未定价Token"]);
                let mut rows: Vec<Vec<String>> = Vec::new();
                if let Some(days) = overview["daily"].as_array() {
                    for d in days {
                        let mut row = vec![
                            d["date"].as_str().unwrap_or("").to_string(),
                            d["total"].as_i64().unwrap_or(0).to_string(),
                        ];
                        for aid in APP_IDS {
                            row.push(d[aid].as_i64().unwrap_or(0).to_string());
                        }
                        row.push(d["calls"].as_i64().unwrap_or(0).to_string());
                        row.push(d["events"].as_i64().unwrap_or(0).to_string());
                        let cost = d["cost_usd"].as_f64().unwrap_or(0.0);
                        row.push(rounded_str(cost, 6));
                        row.push(d["cost_unknown_tokens"].as_i64().unwrap_or(0).to_string());
                        rows.push(row);
                    }
                }
                let filename = format!("token-ledger-daily-{}-{}-{}.csv", range_key, app, today_s);
                Ok(("text/csv; charset=utf-8".into(), Self::csv_text(&headers, &rows), filename))
            }
            "models" => {
                let overview = self.get_overview(range_key, app)?;
                let headers = [
                    "排名", "模型", "应用", "总Token", "占比%", "输入_未缓存Token", "缓存读取Token",
                    "缓存写入Token", "输出Token", "其中推理Token", "未拆分Token", "调用或记录",
                    "响应记录数", "已知费用USD", "费用占比%", "已定价Token", "均价USD每百万", "未定价Token", "费用状态",
                ];
                let mut rows: Vec<Vec<String>> = Vec::new();
                if let Some(models) = overview["models"].as_array() {
                    for (idx, m) in models.iter().enumerate() {
                        let apps_join = m["apps"]
                            .as_array()
                            .map(|arr| {
                                arr.iter()
                                    .filter_map(|v| v.as_str())
                                    .map(|a| app_meta(a).name)
                                    .collect::<Vec<_>>()
                                    .join(" / ")
                            })
                            .unwrap_or_default();
                        let cost_usd = m["cost_usd"].as_f64().unwrap_or(0.0);
                        let priced_tokens = m["priced_tokens"].as_i64().unwrap_or(0);
                        let cost_col = if cost_usd != 0.0 {
                            rounded_str(cost_usd, 8)
                        } else if priced_tokens > 0 {
                            "0".to_string()
                        } else {
                            String::new()
                        };
                        let avg_col = m["avg_usd_per_million"]
                            .as_f64()
                            .map(|v| rounded_str(v, 6))
                            .unwrap_or_default();
                        rows.push(vec![
                            (idx + 1).to_string(),
                            m["model"].as_str().unwrap_or("").to_string(),
                            apps_join,
                            m["total_tokens"].as_i64().unwrap_or(0).to_string(),
                            rounded_str(m["share"].as_f64().unwrap_or(0.0), 4),
                            m["input_tokens"].as_i64().unwrap_or(0).to_string(),
                            m["cache_read_tokens"].as_i64().unwrap_or(0).to_string(),
                            m["cache_write_tokens"].as_i64().unwrap_or(0).to_string(),
                            m["output_tokens"].as_i64().unwrap_or(0).to_string(),
                            m["reasoning_tokens"].as_i64().unwrap_or(0).to_string(),
                            m["unknown_tokens"].as_i64().unwrap_or(0).to_string(),
                            m["calls"].as_i64().unwrap_or(0).to_string(),
                            m["events"].as_i64().unwrap_or(0).to_string(),
                            cost_col,
                            rounded_str(m["cost_share"].as_f64().unwrap_or(0.0), 4),
                            priced_tokens.to_string(),
                            avg_col,
                            m["cost_unknown_tokens"].as_i64().unwrap_or(0).to_string(),
                            cost_status_label(m["cost_status"].as_str().unwrap_or("")).to_string(),
                        ]);
                    }
                }
                let filename = format!("token-ledger-models-{}-{}-{}.csv", range_key, app, today_s);
                Ok(("text/csv; charset=utf-8".into(), Self::csv_text(&headers, &rows), filename))
            }
            "sessions" => {
                let data = self.get_sessions(range_key, app, 1000, 0)?;
                let headers = [
                    "应用", "项目", "会话ID", "主要模型", "全部模型", "首次时间", "最近时间",
                    "总Token", "调用或记录", "记录数", "口径", "已知费用USD", "未定价Token", "费用状态",
                ];
                let mut rows: Vec<Vec<String>> = Vec::new();
                if let Some(items) = data["items"].as_array() {
                    for s in items {
                        let app_id = s["app"].as_str().unwrap_or("");
                        let meta = app_meta(app_id);
                        let models_join = s["models"]
                            .as_array()
                            .map(|arr| arr.iter().filter_map(|v| v.as_str()).collect::<Vec<_>>().join(" / "))
                            .unwrap_or_default();
                        let cost_usd = s["cost_usd"].as_f64().unwrap_or(0.0);
                        let priced_tokens = s["priced_tokens"].as_i64().unwrap_or(0);
                        let cost_col = if cost_usd != 0.0 {
                            rounded_str(cost_usd, 8)
                        } else if priced_tokens > 0 {
                            "0".to_string()
                        } else {
                            String::new()
                        };
                        let measurement_label = match s["measurement"].as_str().unwrap_or("") {
                            "exact" => "逐条精确",
                            "aggregate" => "应用汇总",
                            "mixed" => "混合",
                            other => other,
                        };
                        rows.push(vec![
                            meta.name.to_string(),
                            s["project"].as_str().unwrap_or("").to_string(),
                            s["session_id"].as_str().unwrap_or("").to_string(),
                            s["primary_model"].as_str().unwrap_or("").to_string(),
                            models_join,
                            fmt_ts(s["first_ts"].as_i64().unwrap_or(0)),
                            fmt_ts(s["last_ts"].as_i64().unwrap_or(0)),
                            s["total_tokens"].as_i64().unwrap_or(0).to_string(),
                            s["calls"].as_i64().unwrap_or(0).to_string(),
                            s["events"].as_i64().unwrap_or(0).to_string(),
                            measurement_label.to_string(),
                            cost_col,
                            s["cost_unknown_tokens"].as_i64().unwrap_or(0).to_string(),
                            cost_status_label(s["cost_status"].as_str().unwrap_or("")).to_string(),
                        ]);
                    }
                }
                let filename = format!("token-ledger-sessions-{}-{}-{}.csv", range_key, app, today_s);
                Ok(("text/csv; charset=utf-8".into(), Self::csv_text(&headers, &rows), filename))
            }
            _ => Err("不支持的导出类型".into()),
        }
    }
}