"use strict";
const $ = id => document.getElementById(id);
const fmt = value => value === null || value === undefined ? "—" : Number(value).toLocaleString("zh-CN");
const phases = {running:"处理中",completed:"已完成",failed:"已停止",unfinished:"记录未结束"};
const failures = {authentication:"鉴权失败",quota:"余额 / 额度",rate_limit:"请求限流",network:"网络问题",provider:"服务端故障",max_tokens:"输出达到上限",model_step_guard:"达到步数上限",timeout:"超时",interrupted:"已中断",runtime:"运行时错误",credential_missing:"缺少凭据",verification_failed:"校验失败"};
let settings, selected = null, latest = [], dirty = false, followLatest = true;
async function api(path, options = {}) {
  const response = await fetch(path, {cache:"no-store", ...options});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "本机面板暂时不可用");
  return data;
}
function preview() {
  const threshold = Number($("threshold").value) / 100, retention = Number($("retention").value) / 100;
  $("threshold-value").textContent = `${Math.round(threshold * 100)}%`;
  $("retention-value").textContent = `${Math.round(retention * 100)}%`;
  if (!settings) return;
  const budget = settings.runtime_context_window - settings.output_limit;
  const trigger = Math.floor(Math.min(settings.runtime_context_window * threshold, budget - settings.context_headroom));
  const retained = Math.floor(budget * retention);
  $("effective-trigger").textContent = `${fmt(trigger)} Token`;
  $("effective-retained").textContent = `${fmt(retained)} Token`;
  const invalid = retention >= threshold || retained >= trigger;
  $("save").disabled = invalid || !dirty;
  if (dirty) {
    $("save-state").textContent = invalid ? "保留比例过高，请降低到有效触发线以下。" : "有未保存修改；保存后仅影响后续任务。";
    $("save-state").className = invalid ? "help error" : "help";
  }
}
async function loadSettings() {
  settings = await api("/api/settings");
  $("effort").value = settings.values.reasoning_effort;
  $("threshold").value = Math.round(settings.values.context_compaction_ratio * 100);
  $("retention").value = Math.round(settings.values.context_retention_ratio * 100);
  $("fixed-settings").textContent = `${settings.model} · ${settings.max_model_steps} 步 · ${settings.timeout_seconds} 秒`;
  $("timeout").textContent = `${settings.timeout_seconds} 秒总超时保护`;
  dirty = false; preview(); $("save-state").className = "help";
  $("save-state").textContent = "已读取本机设置，当前任务继续使用派发时的配置。";
}
function duration(run) {
  if (run.started_at === null) return "—";
  const end = run.finished_at ?? (run.phase === "running" ? Date.now()/1000 : run.updated_at);
  if (end === null) return "—";
  const seconds = Math.max(0, Math.round(end - run.started_at));
  return seconds < 60 ? `${seconds} 秒` : `${Math.floor(seconds/60)} 分 ${seconds%60} 秒`;
}
function renderRun(run) {
  if (!run) return;
  $("phase").textContent = phases[run.phase] || "未知";
  $("run-id").textContent = run.run_id.slice(0,12);
  $("steps").textContent = `${fmt(run.model_steps)} / ${fmt(run.max_model_steps)}`;
  $("tokens").textContent = fmt(run.usage.total_tokens);
  $("elapsed").textContent = duration(run);
  $("usage-state").textContent = {reported:"已返回的累计用量",partial:"部分用量 · 尚有未结算步骤",not_reported:"尚未返回用量"}[run.usage_status];
  $("last-event").textContent = run.failure_category ? failures[run.failure_category] : run.last_event_type || "旧记录未保存事件类型";
  const stepPercent = run.max_model_steps ? Math.min(100, 100 * run.model_steps / run.max_model_steps) : 0;
  $("step-percent").textContent = run.max_model_steps ? `${Math.round(stepPercent)}%` : "旧记录未保存上限";
  $("step-progress").value = stepPercent;
  for (const [id, field] of [["input","input_tokens"],["output","output_tokens"],["cache-read","cache_read_tokens"],["cache-write","cache_write_tokens"]]) $(id).textContent = fmt(run.usage[field]);
  const pressure = run.context_pressure_tokens, capacity = run.context_window_tokens;
  $("context-percent").textContent = pressure !== null && capacity ? `${(100*pressure/capacity).toFixed(1)}%` : "未知";
  $("context-progress").value = pressure !== null && capacity ? Math.min(100,100*pressure/capacity) : 0;
  $("context-detail").textContent = pressure !== null ? `${fmt(pressure)} / ${fmt(capacity)} Token · 最近一次 API 输入（含缓存）` : "尚无当前上下文用量；压缩后需等待下一次响应刷新";
  $("compactions").textContent = `已记录历史压缩：${fmt(run.compactions)} 次`;
  $("active-settings").textContent = run.reasoning_effort ? `本任务配置：推理 ${run.reasoning_effort} · 触发 ${Math.round(run.context_compaction_ratio*100)}% · 保留 ${Math.round(run.context_retention_ratio*100)}%` : "旧记录未保存派发时的设置。";
}
function renderHistory() {
  const tbody = $("runs");
  if (!latest.length) return;
  tbody.replaceChildren();
  for (const run of latest) {
    const row = document.createElement("tr");
    if (run.run_id === selected) row.className = "selected";
    const first = document.createElement("td"), button = document.createElement("button");
    button.type = "button"; button.className = "run-link"; button.textContent = run.run_id.slice(0,12);
    button.addEventListener("click", () => { selected = run.run_id; followLatest = false; $("follow").textContent="跟随最新任务"; renderHistory(); renderRun(run); });
    first.append(button); row.append(first);
    for (const value of [phases[run.phase], `${fmt(run.model_steps)} / ${fmt(run.max_model_steps)}`, fmt(run.usage.total_tokens), failures[run.failure_category] || run.last_finish_reason || "—"]) {
      const cell = document.createElement("td"); cell.textContent = value; row.append(cell);
    }
    tbody.append(row);
  }
}
async function poll() {
  try {
    const data = await api("/api/status"); latest = data.runs;
    if (followLatest || !selected) selected = latest[0]?.run_id;
    renderHistory(); renderRun(latest.find(run => run.run_id === selected) || latest[0]);
    $("connection").textContent = data.active_count ? `${data.active_count} 个任务处理中` : "已连接 · 本机";
    $("connection").className = "pill"; $("notice").textContent = "";
  } catch (error) {
    $("connection").textContent = "连接中断"; $("connection").className = "pill offline";
    $("notice").textContent = `刷新失败：${error.message}。已显示的数据可能过期。`;
  } finally { setTimeout(poll, 1000); }
}
for (const id of ["effort","threshold","retention"]) $(id).addEventListener("input", () => {dirty = true; preview();});
$("follow").addEventListener("click", () => {followLatest = true; selected=latest[0]?.run_id; $("follow").textContent="正在跟随最新任务"; renderHistory(); renderRun(latest[0]);});
$("reload").addEventListener("click", () => loadSettings().catch(error => {$("save-state").textContent=error.message;}));
$("settings-form").addEventListener("submit", async event => {
  event.preventDefault(); $("save").disabled = true;
  try {
    await api("/api/settings", {method:"POST", headers:{"Content-Type":"application/json","X-DSH-CSRF":document.querySelector('meta[name="dsh-csrf"]').content}, body:JSON.stringify({revision:settings.revision,values:{reasoning_effort:$("effort").value,context_compaction_ratio:Number($("threshold").value)/100,context_retention_ratio:Number($("retention").value)/100}})});
    await loadSettings(); $("save-state").textContent = "已保存；后续 run 和返工使用新设置，当前任务不变。";
  } catch (error) {$("save-state").textContent = error.message; $("save-state").className="help error"; $("save").disabled=false;}
});
loadSettings().catch(error => {$("save-state").textContent=error.message;});
poll();
