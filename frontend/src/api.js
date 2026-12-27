const JSON_HEADERS = { 'Content-Type': 'application/json' };

async function request(path, options = {}) {
  const res = await fetch(path, {
    ...options,
    headers: {
      ...JSON_HEADERS,
      ...(options.headers || {}),
    },
  });
  const text = await res.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { detail: text };
  }
  if (!res.ok) {
    const err = new Error(data?.detail || `Request failed (${res.status})`);
    err.status = res.status;
    throw err;
  }
  return data;
}

export function fetchMetrics() {
  return request('/api/ops/metrics');
}

export function fetchShipments(filters = {}) {
  const params = new URLSearchParams();
  Object.entries(filters).forEach(([k, v]) => {
    if (v && String(v).trim()) params.set(k, String(v).trim());
  });
  const qs = params.toString();
  return request(`/api/ops/shipments${qs ? `?${qs}` : ''}`);
}

export function fetchShipmentDetail(conversationId) {
  return request(`/api/ops/shipments/${encodeURIComponent(conversationId)}`);
}

export function toggleTakeover(conversationId, body = {}) {
  return request(`/api/ops/shipments/${encodeURIComponent(conversationId)}/takeover`, {
    method: 'POST',
    body: JSON.stringify(body),
  });
}

export function sendManualReply(conversationId, payload) {
  return request(`/api/ops/shipments/${encodeURIComponent(conversationId)}/agent-reply`, {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function sendReminder(conversationId) {
  return request(`/api/ops/shipments/${encodeURIComponent(conversationId)}/remind`, {
    method: 'POST',
  });
}

export function syncNdrs(payload = {}) {
  return request('/api/ops/sync-ndr', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function fetchBrands() {
  return request('/api/ops/brands');
}

export function updateBrand(brandId, payload) {
  return request(`/api/ops/brands/${brandId}`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

export function startSimConversation(payload) {
  return request('/api/ops/conversations/start', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function postSimMessage(conversationId, text) {
  return request(`/api/ops/conversations/${encodeURIComponent(conversationId)}/messages`, {
    method: 'POST',
    body: JSON.stringify({ text }),
  });
}
