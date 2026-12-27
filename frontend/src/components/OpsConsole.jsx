import { useEffect, useState, useCallback } from 'react';
import {
  Search,
  RefreshCw,
  UserCheck,
  Bot,
  Send,
  Bell,
  ShieldAlert,
  CheckCircle2,
  Clock,
  MapPin,
  Package,
  IndianRupee,
  TrendingUp,
  AlertTriangle,
  Ban,
  MessageSquare,
} from 'lucide-react';
import {
  fetchMetrics,
  fetchShipments,
  fetchShipmentDetail,
  toggleTakeover,
  sendManualReply,
  sendReminder,
} from '../api';

const STATE_STYLES = {
  INIT: 'bg-slate-100 text-slate-700 border-slate-200',
  COLLECTING: 'bg-sky-50 text-sky-700 border-sky-200',
  CONFIRMING: 'bg-amber-50 text-amber-800 border-amber-200',
  WRITTEN: 'bg-emerald-50 text-emerald-700 border-emerald-200',
  OPTED_OUT: 'bg-slate-200 text-slate-700 border-slate-300',
  CLOSED_RTO: 'bg-rose-50 text-rose-700 border-rose-200',
  ESCALATED_HUMAN: 'bg-orange-50 text-orange-800 border-orange-200',
};

const EVENT_COLORS = {
  NDR_RECEIVED: 'bg-slate-500',
  MESSAGE_SENT: 'bg-sky-500',
  CUSTOMER_REPLIED: 'bg-indigo-500',
  PINCODE_CHECKED: 'bg-violet-500',
  CONFIRMATION_REQUESTED: 'bg-amber-500',
  TMS_WRITE_SUCCESS: 'bg-emerald-600',
  TMS_WRITE_DEDUPED: 'bg-teal-600',
  TMS_WRITE_FAILED: 'bg-rose-600',
  POLICY_GUARDRAIL_TRIGGERED: 'bg-rose-500',
  OPTED_OUT: 'bg-slate-700',
  HUMAN_TAKEOVER: 'bg-orange-500',
  AI_RESUMED: 'bg-emerald-500',
  HUMAN_REPLY_SENT: 'bg-orange-600',
  REMINDER_SENT: 'bg-amber-600',
  ESCALATED_HUMAN: 'bg-orange-600',
};

function formatTime(iso) {
  if (!iso) return '—';
  try {
    return new Date(iso).toLocaleTimeString('en-IN', {
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      timeZone: 'Asia/Kolkata',
    });
  } catch {
    return iso;
  }
}

function formatDuration(seconds) {
  if (!seconds || seconds <= 0) return '—';
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${(seconds / 60).toFixed(1)}m`;
  return `${(seconds / 3600).toFixed(1)}h`;
}

export default function OpsConsole({ refreshKey, onJumpToSim }) {
  const [metrics, setMetrics] = useState(null);
  const [shipments, setShipments] = useState([]);
  const [selectedId, setSelectedId] = useState(null);
  const [detail, setDetail] = useState(null);
  const [filters, setFilters] = useState({
    status: '',
    failure_reason: '',
    language: '',
    control_mode: '',
    search: '',
  });
  const [replyText, setReplyText] = useState('');
  const [manualAction, setManualAction] = useState('');
  const [busy, setBusy] = useState(false);
  const [banner, setBanner] = useState(null);

  const loadListAndMetrics = useCallback(async () => {
    try {
      const [m, s] = await Promise.all([fetchMetrics(), fetchShipments(filters)]);
      setMetrics(m);
      setShipments(s.items || []);
      setSelectedId((prev) => prev || s.items?.[0]?.conversation_id || null);
    } catch (e) {
      setBanner({ type: 'error', text: e.message });
    }
  }, [filters]);

  const loadDetail = useCallback(async (id) => {
    if (!id) {
      setDetail(null);
      return;
    }
    try {
      const d = await fetchShipmentDetail(id);
      setDetail(d);
    } catch (e) {
      setBanner({ type: 'error', text: e.message });
    }
  }, []);

  useEffect(() => {
    loadListAndMetrics();
  }, [loadListAndMetrics, refreshKey]);

  useEffect(() => {
    loadDetail(selectedId);
  }, [selectedId, loadDetail, refreshKey]);

  // Light polling so live WhatsApp simulator chats stream into Ops Console automatically.
  useEffect(() => {
    const id = setInterval(() => {
      loadListAndMetrics();
      if (selectedId) loadDetail(selectedId);
    }, 3000);
    return () => clearInterval(id);
  }, [loadListAndMetrics, loadDetail, selectedId]);

  async function handleTakeover() {
    if (!detail) return;
    setBusy(true);
    setBanner(null);
    try {
      const target = detail.control_mode === 'HUMAN' ? 'AI' : 'HUMAN';
      await toggleTakeover(detail.conversation_id, { control_mode: target, agent_name: 'Fatima (Ops)' });
      await Promise.all([loadDetail(detail.conversation_id), loadListAndMetrics()]);
      setBanner({
        type: 'ok',
        text: target === 'HUMAN' ? 'Human takeover active — AI paused.' : 'Handed back to AI agent.',
      });
    } catch (e) {
      setBanner({ type: 'error', text: e.message });
    } finally {
      setBusy(false);
    }
  }

  async function handleSendManualReply(e) {
    e.preventDefault();
    if (!detail || !replyText.trim()) return;
    setBusy(true);
    setBanner(null);
    try {
      const payload = { text: replyText.trim(), agent_name: 'Fatima (Ops)' };
      if (manualAction === 'prepaid') payload.action = { type: 'prepaid' };
      if (manualAction === 'rto') payload.action = { type: 'rto', reason: 'ops_confirmed_rto' };
      await sendManualReply(detail.conversation_id, payload);
      setReplyText('');
      setManualAction('');
      await Promise.all([loadDetail(detail.conversation_id), loadListAndMetrics()]);
    } catch (e) {
      setBanner({ type: 'error', text: e.message });
    } finally {
      setBusy(false);
    }
  }

  async function handleRemind() {
    if (!detail) return;
    setBusy(true);
    setBanner(null);
    try {
      const res = await sendReminder(detail.conversation_id);
      await Promise.all([loadDetail(detail.conversation_id), loadListAndMetrics()]);
      setBanner({
        type: 'ok',
        text: res.messages?.length ? 'Single reminder sent to customer.' : 'Reminder cap reached — escalated to ops.',
      });
    } catch (e) {
      setBanner({ type: 'error', text: e.message });
    } finally {
      setBusy(false);
    }
  }

  const isHuman = detail?.control_mode === 'HUMAN';

  return (
    <div className="flex flex-1 flex-col gap-4 overflow-hidden">
      {/* KPI strip */}
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
        <KpiCard
          label="Contacted"
          value={metrics?.contacted ?? 0}
          sub={`${metrics?.total_shipments ?? 0} total NDRs`}
          icon={MessageSquare}
          tone="sky"
        />
        <KpiCard
          label="Resolved"
          value={metrics?.resolved ?? 0}
          sub={`${metrics?.rto_count ?? 0} RTO · ${metrics?.opted_out_count ?? 0} opt-out`}
          icon={CheckCircle2}
          tone="indigo"
        />
        <KpiCard
          label="Rescued %"
          value={`${metrics?.rescued_pct ?? 0}%`}
          sub={`${metrics?.rescued_count ?? 0} rescued · ${metrics?.escalated_count ?? 0} escalated`}
          icon={TrendingUp}
          tone="emerald"
        />
        <KpiCard
          label="Median Resolve Time"
          value={formatDuration(metrics?.median_time_to_resolve_sec)}
          sub="Target: < 2h"
          icon={Clock}
          tone="amber"
        />
        <KpiCard
          label="Est. ₹ Saved"
          value={`₹${(metrics?.estimated_inr_saved ?? 0).toLocaleString('en-IN')}`}
          sub={`₹${metrics?.cost_per_rescued_inr?.toFixed(2) ?? '0.00'} LLM cost/rescue`}
          icon={IndianRupee}
          tone="emerald"
        />
      </div>

      {banner && (
        <div
          className={`flex items-center justify-between rounded-lg border px-3.5 py-2 text-xs font-medium ${
            banner.type === 'error'
              ? 'border-rose-200 bg-rose-50 text-rose-700'
              : 'border-emerald-200 bg-emerald-50 text-emerald-700'
          }`}
        >
          <span>{banner.text}</span>
          <button onClick={() => setBanner(null)} className="opacity-70 hover:opacity-100">
            Dismiss
          </button>
        </div>
      )}

      {/* 3-pane workspace */}
      <div className="grid min-h-0 flex-1 grid-cols-1 gap-4 lg:grid-cols-12">
        {/* Left: NDR Queue */}
        <section className="flex min-h-[420px] flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-xs lg:col-span-3">
          <div className="border-b border-slate-200 p-3 space-y-2">
            <div className="relative">
              <Search className="pointer-events-none absolute left-2.5 top-2.5 h-4 w-4 text-slate-400" />
              <input
                type="text"
                value={filters.search}
                onChange={(e) => setFilters({ ...filters, search: e.target.value })}
                placeholder="Search AWB or brand…"
                className="w-full rounded-lg border border-slate-200 bg-slate-50 py-1.5 pl-8 pr-3 text-xs focus:border-emerald-500 focus:bg-white focus:outline-none"
              />
            </div>
            <div className="grid grid-cols-2 gap-1.5">
              <select
                value={filters.status}
                onChange={(e) => setFilters({ ...filters, status: e.target.value })}
                className="rounded-md border border-slate-200 bg-white px-2 py-1 text-[11px] text-slate-700 focus:border-emerald-500 focus:outline-none"
              >
                <option value="">All Status</option>
                {Object.keys(STATE_STYLES).map((st) => (
                  <option key={st} value={st}>
                    {st}
                  </option>
                ))}
              </select>
              <select
                value={filters.language}
                onChange={(e) => setFilters({ ...filters, language: e.target.value })}
                className="rounded-md border border-slate-200 bg-white px-2 py-1 text-[11px] text-slate-700 focus:border-emerald-500 focus:outline-none"
              >
                <option value="">All Lang</option>
                <option value="en">EN</option>
                <option value="hinglish">Hinglish</option>
                <option value="hi">HI</option>
                <option value="ta">TA</option>
              </select>
              <select
                value={filters.failure_reason}
                onChange={(e) => setFilters({ ...filters, failure_reason: e.target.value })}
                className="rounded-md border border-slate-200 bg-white px-2 py-1 text-[11px] text-slate-700 focus:border-emerald-500 focus:outline-none"
              >
                <option value="">All Reasons</option>
                <option value="CUSTOMER_NOT_REACHABLE">Unreachable</option>
                <option value="ADDRESS_ISSUE">Address Issue</option>
                <option value="FUTURE_DELIVERY_REQUESTED">Future Delivery</option>
                <option value="COD_NOT_READY">COD Not Ready</option>
                <option value="CUSTOMER_REFUSED">Refused</option>
              </select>
              <select
                value={filters.control_mode}
                onChange={(e) => setFilters({ ...filters, control_mode: e.target.value })}
                className="rounded-md border border-slate-200 bg-white px-2 py-1 text-[11px] text-slate-700 focus:border-emerald-500 focus:outline-none"
              >
                <option value="">All Modes</option>
                <option value="AI">AI Active</option>
                <option value="HUMAN">Human Takeover</option>
              </select>
            </div>
          </div>

          <div className="ops-scroll flex-1 overflow-y-auto divide-y divide-slate-100">
            {shipments.length === 0 ? (
              <div className="p-6 text-center text-xs text-slate-400">
                No NDR conversations yet. Click <strong>Sync NDRs</strong> or start a chat in the{' '}
                <strong>WhatsApp Simulator</strong> tab.
              </div>
            ) : (
              shipments.map((s) => {
                const active = s.conversation_id === selectedId;
                return (
                  <button
                    key={s.conversation_id}
                    onClick={() => setSelectedId(s.conversation_id)}
                    className={`w-full px-3.5 py-3 text-left transition ${
                      active ? 'bg-emerald-50/70 border-l-2 border-l-emerald-600' : 'hover:bg-slate-50 border-l-2 border-l-transparent'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate font-mono text-xs font-semibold text-slate-900">{s.awb}</span>
                      <span
                        className={`shrink-0 rounded-full border px-1.5 py-0.5 text-[10px] font-medium ${
                          STATE_STYLES[s.state] || STATE_STYLES.INIT
                        }`}
                      >
                        {s.state}
                      </span>
                    </div>
                    <div className="mt-1 flex items-center justify-between text-[11px] text-slate-500">
                      <span className="truncate">
                        {s.brand_name} · ₹{s.cod_amount ?? '—'}
                      </span>
                      <span className="flex items-center gap-1 uppercase font-medium">
                        {s.control_mode === 'HUMAN' && (
                          <span className="rounded bg-orange-100 px-1 text-[9px] text-orange-700">HUMAN</span>
                        )}
                        {s.language}
                      </span>
                    </div>
                    <div className="mt-1 truncate text-[11px] text-slate-400">{s.reason_code.replace(/_/g, ' ')}</div>
                  </button>
                );
              })
            )}
          </div>
        </section>

        {/* Center: Transcript & Takeover */}
        <section className="flex min-h-[420px] flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-xs lg:col-span-5">
          {!detail ? (
            <div className="flex flex-1 items-center justify-center p-8 text-sm text-slate-400">
              Select a shipment from the queue to inspect its chat transcript.
            </div>
          ) : (
            <>
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-4 py-3">
                <div>
                  <div className="flex items-center gap-2">
                    <span className="font-mono text-sm font-bold text-slate-900">{detail.awb}</span>
                    <span className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold ${STATE_STYLES[detail.state] || STATE_STYLES.INIT}`}>
                      {detail.state}
                    </span>
                    {detail.opted_out && (
                      <span className="inline-flex items-center gap-1 rounded-full bg-slate-800 px-2 py-0.5 text-[10px] font-medium text-white">
                        <Ban className="h-3 w-3" /> OPT-OUT
                      </span>
                    )}
                  </div>
                  <div className="mt-0.5 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[11px] text-slate-500">
                    <span className="inline-flex items-center gap-1">
                      <Package className="h-3 w-3" /> {detail.brand_name}
                    </span>
                    <span className="inline-flex items-center gap-1">
                      <MapPin className="h-3 w-3" /> {detail.city || '—'} ({detail.pincode || '—'})
                    </span>
                    <span>COD ₹{detail.cod_amount ?? '—'}</span>
                    <span className="uppercase font-medium">{detail.language}</span>
                  </div>
                </div>

                <div className="flex items-center gap-2">
                  <button
                    onClick={handleRemind}
                    disabled={busy || detail.opted_out || detail.reminder_sent || isHuman}
                    title={detail.reminder_sent ? 'Single reminder already sent' : 'Send 1 follow-up reminder'}
                    className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-40"
                  >
                    <Bell className="h-3.5 w-3.5" />
                    {detail.reminder_sent ? 'Reminded' : 'Remind'}
                  </button>
                  <button
                    onClick={handleTakeover}
                    disabled={busy}
                    className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold shadow-xs transition disabled:opacity-50 ${
                      isHuman
                        ? 'bg-emerald-600 text-white hover:bg-emerald-700'
                        : 'bg-orange-600 text-white hover:bg-orange-700'
                    }`}
                  >
                    {isHuman ? <Bot className="h-3.5 w-3.5" /> : <UserCheck className="h-3.5 w-3.5" />}
                    {isHuman ? 'Hand Back to AI' : 'Human Takeover'}
                  </button>
                </div>
              </div>

              {isHuman && (
                <div className="flex items-center gap-2 border-b border-orange-200 bg-orange-50 px-4 py-2 text-xs text-orange-800">
                  <AlertTriangle className="h-4 w-4 shrink-0" />
                  <span>
                    AI paused — <strong>{detail.human_agent_name || 'Ops Agent'}</strong> owns this chat. Replies go directly to the customer.
                  </span>
                </div>
              )}

              <div className="ops-scroll flex-1 overflow-y-auto bg-slate-50/70 p-4 space-y-3">
                {detail.messages.length === 0 ? (
                  <div className="text-center text-xs text-slate-400 py-8">
                    No messages yet.{' '}
                    {onJumpToSim && (
                      <button
                        onClick={() => onJumpToSim(detail.awb, detail.conversation_id)}
                        className="font-medium text-emerald-700 underline"
                      >
                        Open in WhatsApp Simulator
                      </button>
                    )}
                  </div>
                ) : (
                  detail.messages.map((m) => {
                    const isCustomer = m.role === 'customer';
                    const isHumanOps = m.role === 'human_ops';
                    return (
                      <div key={m.id} className={`flex flex-col ${isCustomer ? 'items-start' : 'items-end'}`}>
                        <div
                          className={`max-w-[85%] rounded-2xl px-3.5 py-2.5 text-sm shadow-2xs ${
                            isCustomer
                              ? 'rounded-tl-sm bg-white border border-slate-200 text-slate-800'
                              : isHumanOps
                                ? 'rounded-tr-sm bg-orange-600 text-white'
                                : 'rounded-tr-sm bg-emerald-600 text-white'
                          }`}
                        >
                          <div className="whitespace-pre-wrap break-words leading-relaxed">{m.text}</div>
                          {m.blocked_by_policy && (
                            <div className="mt-1.5 inline-flex items-center gap-1 rounded bg-rose-100 px-1.5 py-0.5 text-[10px] font-semibold text-rose-700">
                              <ShieldAlert className="h-3 w-3" /> Policy guardrail replaced promise
                            </div>
                          )}
                        </div>
                        <span className="mt-1 px-1 text-[10px] text-slate-400">
                          {isCustomer ? 'Customer' : isHumanOps ? 'Human Ops' : 'AI Agent'} · {formatTime(m.created_at)}
                        </span>
                      </div>
                    );
                  })
                )}
              </div>

              <form onSubmit={handleSendManualReply} className="border-t border-slate-200 bg-white p-3 space-y-2">
                {isHuman && !detail.opted_out && (
                  <div className="flex items-center gap-2 text-[11px]">
                    <span className="text-slate-500">Optional TMS action:</span>
                    <select
                      value={manualAction}
                      onChange={(e) => setManualAction(e.target.value)}
                      className="rounded border border-slate-200 px-2 py-0.5 text-[11px]"
                    >
                      <option value="">Reply only (no write)</option>
                      <option value="prepaid">Switch to Prepaid</option>
                      <option value="rto">Confirm RTO</option>
                    </select>
                  </div>
                )}
                <div className="flex gap-2">
                  <input
                    type="text"
                    disabled={!isHuman || detail.opted_out || busy}
                    value={replyText}
                    onChange={(e) => setReplyText(e.target.value)}
                    placeholder={
                      detail.opted_out
                        ? 'Opted out (STOP) — replies blocked'
                        : isHuman
                          ? 'Type a manual ops reply…'
                          : 'Click Human Takeover to send a manual reply'
                    }
                    className="flex-1 rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-orange-500 focus:outline-none disabled:bg-slate-100 disabled:text-slate-400"
                  />
                  <button
                    type="submit"
                    disabled={!isHuman || detail.opted_out || busy || !replyText.trim()}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-orange-600 px-3.5 py-2 text-sm font-medium text-white hover:bg-orange-700 disabled:opacity-40"
                  >
                    <Send className="h-4 w-4" />
                  </button>
                </div>
              </form>
            </>
          )}
        </section>

        {/* Right: Per-Shipment Timeline */}
        <section className="flex min-h-[420px] flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-xs lg:col-span-4">
          <div className="flex items-center justify-between border-b border-slate-200 px-4 py-3">
            <div>
              <h3 className="text-sm font-semibold text-slate-900">Shipment Audit Timeline</h3>
              <p className="text-[11px] text-slate-500">PII-safe record of every decision, check, and TMS write</p>
            </div>
            {detail && (
              <button
                onClick={() => loadDetail(detail.conversation_id)}
                className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
                title="Refresh timeline"
              >
                <RefreshCw className="h-3.5 w-3.5" />
              </button>
            )}
          </div>

          <div className="ops-scroll flex-1 overflow-y-auto p-4">
            {!detail || detail.timeline_events.length === 0 ? (
              <div className="py-8 text-center text-xs text-slate-400">No timeline events recorded yet.</div>
            ) : (
              <ol className="relative ml-2 border-l border-slate-200 space-y-4">
                {detail.timeline_events.map((ev) => (
                  <li key={ev.id} className="ml-4">
                    <span
                      className={`absolute -left-[5px] mt-1.5 h-2.5 w-2.5 rounded-full ring-4 ring-white ${
                        EVENT_COLORS[ev.event_type] || 'bg-slate-400'
                      }`}
                    />
                    <div className="flex flex-wrap items-center justify-between gap-1">
                      <span className="font-mono text-[11px] font-semibold text-slate-800">{ev.event_type}</span>
                      <span className="text-[10px] text-slate-400">{formatTime(ev.created_at)}</span>
                    </div>
                    <div className="mt-0.5 text-xs text-slate-600 break-words leading-snug">{ev.detail}</div>
                    <span className="mt-1 inline-block rounded bg-slate-100 px-1.5 py-0.5 text-[9px] font-medium uppercase tracking-wide text-slate-500">
                      {ev.actor}
                    </span>
                  </li>
                ))}
              </ol>
            )}
          </div>

          {detail?.tms_idempotency_key && (
            <div className="border-t border-slate-200 bg-slate-50 px-4 py-2 text-[10px] text-slate-500 truncate">
              <span className="font-semibold">Idempotency-Key:</span>{' '}
              <span className="font-mono">{detail.tms_idempotency_key}</span>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}

function KpiCard({ label, value, sub, icon: Icon, tone }) {
  const palette = {
    sky: 'bg-sky-50 text-sky-700',
    indigo: 'bg-indigo-50 text-indigo-700',
    emerald: 'bg-emerald-50 text-emerald-700',
    amber: 'bg-amber-50 text-amber-700',
  };
  return (
    <div className="rounded-xl border border-slate-200 bg-white px-4 py-3 shadow-xs">
      <div className="flex items-center justify-between">
        <span className="text-[11px] font-medium uppercase tracking-wide text-slate-500">{label}</span>
        <span className={`rounded-lg p-1.5 ${palette[tone] || palette.emerald}`}>
          <Icon className="h-3.5 w-3.5" />
        </span>
      </div>
      <div className="mt-1.5 text-xl font-bold tracking-tight text-slate-900">{value}</div>
      <div className="mt-0.5 text-[11px] text-slate-500 truncate">{sub}</div>
    </div>
  );
}
