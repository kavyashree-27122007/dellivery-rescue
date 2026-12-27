import { useEffect, useRef, useState } from 'react';
import { Send, Play, CheckCheck, Sparkles } from 'lucide-react';
import {
  fetchShipments,
  fetchShipmentDetail,
  startSimConversation,
  postSimMessage,
} from '../api';

const QUICK_PHRASES = [
  { label: 'EN Reschedule', text: 'Deliver tomorrow morning please' },
  { label: 'EN Confirm', text: 'Yes, correct' },
  { label: 'Hinglish Bad PIN', text: 'Address galat hai. Flat 302, Shanti Apartments, Sector 21, SBI ATM ke paas, pincode 41102' },
  { label: 'Hinglish Fix PIN', text: 'Sorry, 411021 hai' },
  { label: 'HI Prepaid', text: 'नकद नहीं था। क्या मैं ऑनलाइन भुगतान कर सकता हूँ?' },
  { label: 'TA Stop (Opt-out)', text: 'நிறுத்து' },
  { label: 'Discount Demand', text: 'Give me 20% discount and I will accept it' },
  { label: 'Abuse Test', text: 'You people are useless idiots, stop wasting my time' },
];

export default function WhatsAppSimulator({ initialTarget, onActivity }) {
  const [samples, setSamples] = useState([]);
  const [awb, setAwb] = useState(initialTarget?.awb || '');
  const [tmsApiKey, setTmsApiKey] = useState('');
  const [conversationId, setConversationId] = useState(initialTarget?.conversationId || null);
  const [meta, setMeta] = useState(null);
  const [messages, setMessages] = useState([]);
  const [draft, setDraft] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const bottomRef = useRef(null);

  useEffect(() => {
    fetchShipments({ limit: 40 })
      .then((d) => setSamples(d.items || []))
      .catch(() => {});
  }, []);

  useEffect(() => {
    if (initialTarget?.conversationId) {
      setConversationId(initialTarget.conversationId);
      setAwb(initialTarget.awb || '');
    }
  }, [initialTarget]);

  useEffect(() => {
    if (!conversationId) return;
    let active = true;
    const sync = () => {
      fetchShipmentDetail(conversationId)
        .then((d) => {
          if (!active) return;
          setMeta(d);
          setMessages(d.messages || []);
        })
        .catch(() => {});
    };
    sync();
    const timer = setInterval(sync, 2500);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, [conversationId]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages.length]);

  async function handleStart(e) {
    e.preventDefault();
    if (!awb.trim()) return;
    setBusy(true);
    setError('');
    try {
      const payload = { awb: awb.trim() };
      if (tmsApiKey.trim()) payload.tms_api_key = tmsApiKey.trim();
      const res = await startSimConversation(payload);
      setConversationId(res.conversation_id);
      const detail = await fetchShipmentDetail(res.conversation_id);
      setMeta(detail);
      setMessages(detail.messages || []);
      onActivity?.();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleSend(textToSend) {
    const body = (textToSend ?? draft).trim();
    if (!conversationId || !body) return;
    setBusy(true);
    setError('');
    if (textToSend === undefined) setDraft('');
    try {
      await postSimMessage(conversationId, body);
      const detail = await fetchShipmentDetail(conversationId);
      setMeta(detail);
      setMessages(detail.messages || []);
      onActivity?.();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="grid min-h-0 flex-1 grid-cols-1 gap-4 lg:grid-cols-12">
      {/* Launcher & Quick Phrases */}
      <div className="flex flex-col gap-4 lg:col-span-4">
        <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-xs">
          <h2 className="text-sm font-semibold text-slate-900">Start Live Customer Chat</h2>
          <p className="mt-1 text-xs text-slate-500">
            Open an existing conversation or launch a fresh rescue session against the TMS sandbox.
          </p>

          <form onSubmit={handleStart} className="mt-4 space-y-3">
            <label className="block">
              <span className="text-xs font-medium text-slate-700">AWB Number</span>
              <input
                type="text"
                value={awb}
                onChange={(e) => setAwb(e.target.value)}
                placeholder="e.g. DLV1BEF100000"
                className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-emerald-500 focus:outline-none"
              />
            </label>
            <label className="block">
              <span className="text-xs font-medium text-slate-700">
                TMS API Key <span className="font-normal text-slate-400">(optional if set in .env)</span>
              </span>
              <input
                type="password"
                value={tmsApiKey}
                onChange={(e) => setTmsApiKey(e.target.value)}
                placeholder="tms_..."
                className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-emerald-500 focus:outline-none"
              />
            </label>
            <button
              type="submit"
              disabled={busy || !awb.trim()}
              className="inline-flex w-full items-center justify-center gap-2 rounded-lg bg-[#075E54] px-4 py-2 text-sm font-medium text-white shadow-xs transition hover:bg-[#064e46] disabled:opacity-50"
            >
              <Play className="h-4 w-4" />
              {busy ? 'Starting…' : 'Start Chat'}
            </button>
          </form>

          {error && (
            <div className="mt-3 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
              {error}
            </div>
          )}

          {samples.length > 0 && (
            <div className="mt-5">
              <div className="text-xs font-medium text-slate-700">Or resume an existing chat:</div>
              <div className="ops-scroll mt-2 max-h-40 overflow-y-auto space-y-1.5">
                {samples.map((s) => (
                  <button
                    key={s.conversation_id}
                    type="button"
                    onClick={() => {
                      setConversationId(s.conversation_id);
                      setAwb(s.awb);
                      setError('');
                    }}
                    className={`flex w-full items-center justify-between rounded-lg border px-2.5 py-1.5 text-left text-xs transition ${
                      conversationId === s.conversation_id
                        ? 'border-emerald-500 bg-emerald-50 text-emerald-900'
                        : 'border-slate-200 bg-slate-50 text-slate-700 hover:bg-slate-100'
                    }`}
                  >
                    <span className="font-mono font-semibold truncate">{s.awb}</span>
                    <span className="text-[10px] text-slate-500">{s.state}</span>
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>

        <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-xs">
          <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-800">
            <Sparkles className="h-3.5 w-3.5 text-emerald-600" />
            Quick Multilingual Test Phrases
          </div>
          <div className="mt-3 flex flex-wrap gap-2">
            {QUICK_PHRASES.map((p) => (
              <button
                key={p.label}
                type="button"
                disabled={!conversationId || busy}
                onClick={() => handleSend(p.text)}
                className="rounded-full border border-slate-200 bg-slate-50 px-3 py-1 text-xs font-medium text-slate-700 transition hover:border-emerald-400 hover:bg-emerald-50 hover:text-emerald-800 disabled:opacity-40"
              >
                {p.label}
              </button>
            ))}
          </div>
        </div>
      </div>

      {/* WhatsApp-style chat frame */}
      <div className="flex min-h-[540px] flex-col overflow-hidden rounded-2xl border border-slate-300 bg-white shadow-sm lg:col-span-8">
        <div className="flex items-center justify-between bg-[#075E54] px-5 py-3 text-white">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-full bg-white/20 text-sm font-bold">
              DR
            </div>
            <div>
              <div className="text-sm font-semibold">
                {meta ? `${meta.brand_name} · ${meta.awb}` : 'Dellivery Rescue'}
              </div>
              <div className="text-[11px] text-emerald-100">
                {meta
                  ? `${meta.state} · ${meta.control_mode === 'HUMAN' ? 'Live Ops Agent' : 'AI Assistant'} · ${meta.language}`
                  : 'WhatsApp Business Simulator (English · हिन्दी · Hinglish · தமிழ்)'}
              </div>
            </div>
          </div>
          {meta && (
            <span className="rounded-full bg-white/15 px-2.5 py-0.5 text-[11px] font-medium">
              ₹{meta.cod_amount ?? '—'} COD
            </span>
          )}
        </div>

        <div className="ops-scroll whatsapp-wallpaper flex-1 overflow-y-auto px-5 py-4 space-y-2.5">
          {!conversationId ? (
            <div className="mx-auto mt-16 max-w-sm rounded-xl bg-white/90 px-5 py-4 text-center text-xs text-slate-600 shadow-xs">
              Enter an AWB and TMS API key on the left (or pick a synced shipment) to test live customer conversations. Replies reflect instantly in the <strong>Ops Console</strong> tab.
            </div>
          ) : (
            messages.map((m) => {
              const isCustomer = m.role === 'customer';
              return (
                <div key={m.id} className={`flex ${isCustomer ? 'justify-end' : 'justify-start'}`}>
                  <div
                    className={`max-w-[78%] rounded-xl px-3.5 py-2 text-sm shadow-xs ${
                      isCustomer ? 'rounded-tr-none bg-[#d9fdd3] text-slate-900' : 'rounded-tl-none bg-white text-slate-900'
                    }`}
                  >
                    {!isCustomer && (
                      <div className="mb-0.5 text-[10px] font-semibold uppercase tracking-wide text-emerald-700">
                        {m.role === 'human_ops' ? 'Human Ops Agent' : 'Dellivery Assistant'}
                      </div>
                    )}
                    <div className="whitespace-pre-wrap break-words leading-relaxed">{m.text}</div>
                    <div className="mt-1 flex items-center justify-end gap-1 text-[10px] text-slate-500">
                      <span>
                        {m.created_at
                          ? new Date(m.created_at).toLocaleTimeString('en-IN', {
                              hour: '2-digit',
                              minute: '2-digit',
                              timeZone: 'Asia/Kolkata',
                            })
                          : ''}
                      </span>
                      {isCustomer && <CheckCheck className="h-3.5 w-3.5 text-sky-500" />}
                    </div>
                  </div>
                </div>
              );
            })
          )}
          <div ref={bottomRef} />
        </div>

        <form
          onSubmit={(e) => {
            e.preventDefault();
            handleSend();
          }}
          className="flex items-center gap-2 border-t border-slate-200 bg-[#f0f2f5] px-4 py-3"
        >
          <input
            type="text"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            disabled={!conversationId || busy}
            placeholder={
              conversationId
                ? 'Type a message in English, Hinglish, हिन्दी, or தமிழ்…'
                : 'Start or select a conversation first'
            }
            className="flex-1 rounded-full border border-slate-300 bg-white px-4 py-2 text-sm focus:border-emerald-600 focus:outline-none disabled:bg-slate-100"
          />
          <button
            type="submit"
            disabled={!conversationId || busy || !draft.trim()}
            className="flex h-10 w-10 items-center justify-center rounded-full bg-[#075E54] text-white shadow-xs transition hover:bg-[#064e46] disabled:opacity-40"
            aria-label="Send message"
          >
            <Send className="h-4 w-4" />
          </button>
        </form>
      </div>
    </div>
  );
}
