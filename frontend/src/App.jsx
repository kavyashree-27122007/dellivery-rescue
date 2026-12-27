import { useState } from 'react';
import { RefreshCw, Settings2, LayoutDashboard, MessageCircle, ShieldCheck } from 'lucide-react';
import OpsConsole from './components/OpsConsole';
import WhatsAppSimulator from './components/WhatsAppSimulator';
import BrandDrawer from './components/BrandDrawer';
import { syncNdrs } from './api';

export default function App() {
  const [tab, setTab] = useState('ops');
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [toast, setToast] = useState(null);
  const [refreshKey, setRefreshKey] = useState(0);
  const [simTarget, setSimTarget] = useState(null);

  async function handleSync() {
    setSyncing(true);
    setToast(null);
    try {
      const res = await syncNdrs({ max_pages: 1, per_page: 50 });
      setRefreshKey((k) => k + 1);
      setToast({
        type: 'ok',
        text: `Synced ${res.imported} new NDRs (${res.skipped} already tracked).`,
      });
    } catch (e) {
      setToast({ type: 'error', text: e.message });
    } finally {
      setSyncing(false);
    }
  }

  function handleJumpToSim(awb, conversationId) {
    setSimTarget({ awb, conversationId });
    setTab('sim');
  }

  return (
    <div className="flex min-h-screen flex-col bg-slate-50">
      {/* Top navigation */}
      <header className="sticky top-0 z-30 border-b border-slate-200 bg-white/95 backdrop-blur">
        <div className="mx-auto flex max-w-[1600px] flex-wrap items-center justify-between gap-3 px-4 py-3 sm:px-6">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-emerald-600 text-white shadow-xs">
              <ShieldCheck className="h-5 w-5" />
            </div>
            <div>
              <h1 className="text-sm font-bold tracking-tight text-slate-900">Dellivery Rescue</h1>
              <p className="text-[11px] text-slate-500">AI COD NDR Rescue Console</p>
            </div>
          </div>

          <nav className="flex rounded-xl bg-slate-100 p-1">
            <button
              onClick={() => setTab('ops')}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3.5 py-1.5 text-xs font-semibold transition ${
                tab === 'ops' ? 'bg-white text-slate-900 shadow-xs' : 'text-slate-600 hover:text-slate-900'
              }`}
            >
              <LayoutDashboard className="h-3.5 w-3.5" />
              Ops Console
            </button>
            <button
              onClick={() => setTab('sim')}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3.5 py-1.5 text-xs font-semibold transition ${
                tab === 'sim' ? 'bg-white text-slate-900 shadow-xs' : 'text-slate-600 hover:text-slate-900'
              }`}
            >
              <MessageCircle className="h-3.5 w-3.5" />
              WhatsApp Simulator
            </button>
          </nav>

          <div className="flex items-center gap-2">
            <button
              onClick={() => setDrawerOpen(true)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              <Settings2 className="h-3.5 w-3.5" />
              Brands
            </button>
            <button
              onClick={handleSync}
              disabled={syncing}
              className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white shadow-xs hover:bg-emerald-700 disabled:opacity-60"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${syncing ? 'animate-spin' : ''}`} />
              {syncing ? 'Syncing…' : 'Sync NDRs from TMS'}
            </button>
          </div>
        </div>
      </header>

      {toast && (
        <div className="mx-auto mt-3 w-full max-w-[1600px] px-4 sm:px-6">
          <div
            className={`flex items-center justify-between rounded-lg border px-4 py-2 text-xs font-medium ${
              toast.type === 'error'
                ? 'border-rose-200 bg-rose-50 text-rose-700'
                : 'border-emerald-200 bg-emerald-50 text-emerald-700'
            }`}
          >
            <span>{toast.text}</span>
            <button onClick={() => setToast(null)} className="opacity-70 hover:opacity-100">
              Dismiss
            </button>
          </div>
        </div>
      )}

      <main className="mx-auto flex w-full max-w-[1600px] flex-1 flex-col p-4 sm:p-6">
        {tab === 'ops' ? (
          <OpsConsole refreshKey={refreshKey} onJumpToSim={handleJumpToSim} />
        ) : (
          <WhatsAppSimulator
            initialTarget={simTarget}
            onActivity={() => setRefreshKey((k) => k + 1)}
          />
        )}
      </main>

      <BrandDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        onSaved={() => setRefreshKey((k) => k + 1)}
      />
    </div>
  );
}
