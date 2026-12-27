import * as React from 'react';
import { createRoot } from 'react-dom/client';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import App from './App';
import { buildAppUrl } from './lib/routes';
import { applyTheme, getStoredTheme } from './lib/theme';
import './index.css';

applyTheme(getStoredTheme());

function maybeCompleteQrPairing(): void {
  if (typeof window === 'undefined') return;
  const params = new URLSearchParams(window.location.search);
  const cid = params.get('pair_cid')?.trim();
  const code = params.get('pair_code')?.trim();
  if (!cid || !code) return;
  fetch(buildAppUrl('/api/v1/pair/complete'), {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ challenge_id: cid, one_time_code: code }),
  })
    .then((resp) => {
      if (!resp.ok) return;
      params.delete('pair_cid');
      params.delete('pair_code');
      const query = params.toString();
      const target = `${window.location.pathname}${query ? `?${query}` : ''}${window.location.hash}`;
      window.history.replaceState(window.history.state, '', target);
    })
    .catch(() => {});
}

maybeCompleteQrPairing();

const queryClient = new QueryClient({
  defaultOptions: { queries: { refetchOnWindowFocus: false } },
});

const rootElement = document.getElementById('root');
if (rootElement) {
  createRoot(rootElement).render(
    <React.StrictMode>
      <QueryClientProvider client={queryClient}>
        <App />
      </QueryClientProvider>
    </React.StrictMode>,
  );
}
