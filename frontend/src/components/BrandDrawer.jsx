import { useEffect, useState } from 'react';
import { X, Save, ShieldCheck, CheckCircle2 } from 'lucide-react';
import { fetchBrands, updateBrand } from '../api';

const LANG_OPTIONS = [
  { code: 'en', label: 'English' },
  { code: 'hi', label: 'Hindi (हिन्दी)' },
  { code: 'hinglish', label: 'Hinglish' },
  { code: 'ta', label: 'Tamil (தமிழ்)' },
  { code: 'tanglish', label: 'Tanglish' },
];

const TONE_OPTIONS = [
  'empathetic_concise',
  'warm_friendly',
  'crisp_helpful',
  'friendly_casual',
  'warm_reassuring',
  'crisp_professional',
  'helpful_clear',
];

export default function BrandDrawer({ open, onClose, onSaved }) {
  const [brands, setBrands] = useState([]);
  const [selectedId, setSelectedId] = useState(null);
  const [form, setForm] = useState(null);
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState(null);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!open) return;
    setError('');
    setStatus(null);
    fetchBrands()
      .then((data) => {
        const list = data.items || [];
        setBrands(list);
        if (list.length > 0) {
          const current = list.find((b) => b.id === selectedId) || list[0];
          setSelectedId(current.id);
          setForm(toForm(current));
        }
      })
      .catch((e) => setError(e.message));
  }, [open]);

  function toForm(b) {
    return {
      tone: b.tone,
      default_language: b.default_language,
      supported_languages: [...(b.supported_languages || ['en'])],
      allow_prepaid_switch: Boolean(b.allow_prepaid_switch),
      allow_address_update: Boolean(b.allow_address_update),
      allow_sunday_delivery: Boolean(b.allow_sunday_delivery),
      max_reminders: b.max_reminders ?? 1,
      allow_reattempt_days: b.allow_reattempt_days ?? 3,
      ops_contact_info: b.ops_contact_info || '',
      blocked_promises: (b.blocked_promises || []).join(', '),
    };
  }

  function handleSelect(b) {
    setSelectedId(b.id);
    setForm(toForm(b));
    setStatus(null);
    setError('');
  }

  function toggleLang(code) {
    setForm((prev) => {
      const exists = prev.supported_languages.includes(code);
      const next = exists
        ? prev.supported_languages.filter((l) => l !== code)
        : [...prev.supported_languages, code];
      return { ...prev, supported_languages: next.length ? next : [prev.default_language] };
    });
  }

  async function handleSave(e) {
    e.preventDefault();
    if (!selectedId || !form) return;
    setSaving(true);
    setError('');
    setStatus(null);
    try {
      const updated = await updateBrand(selectedId, {
        tone: form.tone,
        default_language: form.default_language,
        supported_languages: form.supported_languages,
        allow_prepaid_switch: form.allow_prepaid_switch,
        allow_address_update: form.allow_address_update,
        allow_sunday_delivery: form.allow_sunday_delivery,
        max_reminders: Number(form.max_reminders),
        allow_reattempt_days: Number(form.allow_reattempt_days),
        ops_contact_info: form.ops_contact_info,
        blocked_promises: form.blocked_promises
          .split(',')
          .map((s) => s.trim())
          .filter(Boolean),
      });
      setBrands((prev) => prev.map((b) => (b.id === updated.id ? updated : b)));
      setStatus(`Saved ${updated.brand_name} configuration.`);
      onSaved?.();
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  if (!open) return null;

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-slate-900/35 backdrop-blur-[1px]">
      <div className="flex h-full w-full max-w-2xl flex-col bg-white shadow-2xl">
        <div className="flex items-center justify-between border-b border-slate-200 px-6 py-4">
          <div className="flex items-center gap-2.5">
            <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-emerald-50 text-emerald-700">
              <ShieldCheck className="h-5 w-5" />
            </div>
            <div>
              <h2 className="text-base font-semibold text-slate-900">Brand Guardrails & Config</h2>
              <p className="text-xs text-slate-500">Per-brand tone, allowed actions, and supported languages</p>
            </div>
          </div>
          <button
            onClick={onClose}
            className="rounded-lg p-1.5 text-slate-400 transition hover:bg-slate-100 hover:text-slate-700"
            aria-label="Close drawer"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        <div className="grid min-h-0 flex-1 grid-cols-12">
          {/* Brand list */}
          <div className="ops-scroll col-span-4 overflow-y-auto border-r border-slate-200 bg-slate-50/70 p-3">
            {brands.map((b) => (
              <button
                key={b.id}
                onClick={() => handleSelect(b)}
                className={`mb-1.5 w-full rounded-lg px-3 py-2.5 text-left transition ${
                  b.id === selectedId
                    ? 'bg-emerald-600 text-white shadow-sm'
                    : 'bg-white text-slate-800 hover:bg-slate-100 border border-slate-200/70'
                }`}
              >
                <div className="truncate text-sm font-medium">{b.brand_name}</div>
                <div
                  className={`mt-0.5 text-[11px] ${
                    b.id === selectedId ? 'text-emerald-100' : 'text-slate-500'
                  }`}
                >
                  {b.default_language} · {b.allow_prepaid_switch ? 'Prepaid OK' : 'No Prepaid'}
                </div>
              </button>
            ))}
          </div>

          {/* Edit form */}
          <div className="ops-scroll col-span-8 overflow-y-auto p-6">
            {error && (
              <div className="mb-4 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
                {error}
              </div>
            )}
            {status && (
              <div className="mb-4 flex items-center gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs text-emerald-700">
                <CheckCircle2 className="h-4 w-4" />
                {status}
              </div>
            )}

            {form && (
              <form onSubmit={handleSave} className="space-y-4">
                <div className="grid grid-cols-2 gap-4">
                  <label className="block">
                    <span className="text-xs font-medium text-slate-700">Agent Tone</span>
                    <select
                      value={form.tone}
                      onChange={(e) => setForm({ ...form, tone: e.target.value })}
                      className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-emerald-500 focus:outline-none"
                    >
                      {TONE_OPTIONS.map((t) => (
                        <option key={t} value={t}>
                          {t}
                        </option>
                      ))}
                    </select>
                  </label>

                  <label className="block">
                    <span className="text-xs font-medium text-slate-700">Default Language</span>
                    <select
                      value={form.default_language}
                      onChange={(e) => setForm({ ...form, default_language: e.target.value })}
                      className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-emerald-500 focus:outline-none"
                    >
                      {LANG_OPTIONS.map((l) => (
                        <option key={l.code} value={l.code}>
                          {l.label}
                        </option>
                      ))}
                    </select>
                  </label>
                </div>

                <div>
                  <span className="text-xs font-medium text-slate-700">Supported Languages</span>
                  <div className="mt-2 flex flex-wrap gap-2">
                    {LANG_OPTIONS.map((l) => {
                      const active = form.supported_languages.includes(l.code);
                      return (
                        <button
                          key={l.code}
                          type="button"
                          onClick={() => toggleLang(l.code)}
                          className={`rounded-full px-3 py-1 text-xs font-medium border transition ${
                            active
                              ? 'border-emerald-600 bg-emerald-50 text-emerald-700'
                              : 'border-slate-200 bg-white text-slate-500 hover:bg-slate-50'
                          }`}
                        >
                          {l.label}
                        </button>
                      );
                    })}
                  </div>
                </div>

                <div className="rounded-xl border border-slate-200 bg-slate-50/70 p-4 space-y-2.5">
                  <div className="text-xs font-semibold uppercase tracking-wide text-slate-500">
                    Allowed Actions
                  </div>
                  <label className="flex items-center justify-between text-sm text-slate-700">
                    <span>Switch COD → Prepaid (`switch_to_prepaid`)</span>
                    <input
                      type="checkbox"
                      checked={form.allow_prepaid_switch}
                      onChange={(e) => setForm({ ...form, allow_prepaid_switch: e.target.checked })}
                      className="h-4 w-4 accent-emerald-600"
                    />
                  </label>
                  <label className="flex items-center justify-between text-sm text-slate-700">
                    <span>Address Correction (`update_address`)</span>
                    <input
                      type="checkbox"
                      checked={form.allow_address_update}
                      onChange={(e) => setForm({ ...form, allow_address_update: e.target.checked })}
                      className="h-4 w-4 accent-emerald-600"
                    />
                  </label>
                  <label className="flex items-center justify-between text-sm text-slate-700">
                    <span>Allow Sunday Re-attempts</span>
                    <input
                      type="checkbox"
                      checked={form.allow_sunday_delivery}
                      onChange={(e) => setForm({ ...form, allow_sunday_delivery: e.target.checked })}
                      className="h-4 w-4 accent-emerald-600"
                    />
                  </label>
                </div>

                <div className="grid grid-cols-2 gap-4">
                  <label className="block">
                    <span className="text-xs font-medium text-slate-700">Max Reminders (no-reply)</span>
                    <input
                      type="number"
                      min={0}
                      max={5}
                      value={form.max_reminders}
                      onChange={(e) => setForm({ ...form, max_reminders: e.target.value })}
                      className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-emerald-500 focus:outline-none"
                    />
                  </label>
                  <label className="block">
                    <span className="text-xs font-medium text-slate-700">Max Re-attempt Days</span>
                    <input
                      type="number"
                      min={0}
                      max={7}
                      value={form.allow_reattempt_days}
                      onChange={(e) => setForm({ ...form, allow_reattempt_days: e.target.value })}
                      className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-emerald-500 focus:outline-none"
                    />
                  </label>
                </div>

                <label className="block">
                  <span className="text-xs font-medium text-slate-700">Ops Contact Info (for polite close)</span>
                  <input
                    type="text"
                    value={form.ops_contact_info}
                    onChange={(e) => setForm({ ...form, ops_contact_info: e.target.value })}
                    className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-emerald-500 focus:outline-none"
                  />
                </label>

                <label className="block">
                  <span className="text-xs font-medium text-slate-700">Blocked Promise Keywords (comma-separated)</span>
                  <textarea
                    rows={2}
                    value={form.blocked_promises}
                    onChange={(e) => setForm({ ...form, blocked_promises: e.target.value })}
                    className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-emerald-500 focus:outline-none"
                  />
                </label>

                <div className="pt-2 flex justify-end">
                  <button
                    type="submit"
                    disabled={saving}
                    className="inline-flex items-center gap-2 rounded-lg bg-emerald-600 px-4 py-2 text-sm font-medium text-white shadow-sm transition hover:bg-emerald-700 disabled:opacity-50"
                  >
                    <Save className="h-4 w-4" />
                    {saving ? 'Saving…' : 'Save Brand Rules'}
                  </button>
                </div>
              </form>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
