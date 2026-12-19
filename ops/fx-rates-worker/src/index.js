// Daily USD-based exchange rates (MXN, CAD, EUR) from exchangerate-api.com.
//
// Cron: fetches once a day and stores `latest` plus a dated copy `YYYY-MM-DD`
// in KV, in the same shape as the box's data/exchange_rates.json:
//   {"last_updated": ISO, "base_code": "USD", "rates": {"MXN": .., "CAD": .., "EUR": ..},
//    "source": "exchangerate-api", "source_updated": "<provider timestamp>"}
// GET /latest            -> latest rates
// GET /YYYY-MM-DD        -> the rates stored that day (404 when none)
// GET /refresh (POST)    -> fetch now (needs Authorization: Bearer <Secrets Store fx_rates_refresh_token>)

const WANTED = ["MXN", "CAD", "EUR"];

async function fetchRates(env) {
  const key = await env.EXCHANGE_RATE_API_KEY.get();
  const res = await fetch(`https://v6.exchangerate-api.com/v6/${key}/latest/USD`);
  if (!res.ok) throw new Error(`exchangerate-api HTTP ${res.status}`);
  const body = await res.json();
  if (body.result !== "success") throw new Error(`exchangerate-api: ${body["error-type"] || "error"}`);
  const rates = {};
  for (const cur of WANTED) {
    const value = body.conversion_rates?.[cur];
    if (typeof value !== "number" || !(value > 0)) throw new Error(`missing rate ${cur}`);
    rates[cur] = value;
  }
  return {
    last_updated: new Date().toISOString(),
    base_code: "USD",
    rates,
    source: "exchangerate-api",
    source_updated: body.time_last_update_utc || null,
  };
}

async function refresh(env) {
  const record = await fetchRates(env);
  const json = JSON.stringify(record);
  const day = record.last_updated.slice(0, 10);
  await env.FX.put("latest", json);
  await env.FX.put(day, json);
  return record;
}

const jsonResponse = (body, status = 200) =>
  new Response(typeof body === "string" ? body : JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", "cache-control": "public, max-age=900" },
  });

export default {
  async scheduled(_event, env, ctx) {
    ctx.waitUntil(refresh(env));
  },

  async fetch(request, env) {
    const path = new URL(request.url).pathname.replace(/\/+$/, "") || "/latest";
    if (path === "/refresh") {
      const token = env.REFRESH_TOKEN ? await env.REFRESH_TOKEN.get() : "";
      if (request.method !== "POST" || !token ||
          request.headers.get("authorization") !== `Bearer ${token}`) {
        return jsonResponse({ error: "forbidden" }, 403);
      }
      try {
        return jsonResponse(await refresh(env));
      } catch (err) {
        return jsonResponse({ error: String(err.message || err) }, 502);
      }
    }
    const key = path === "/latest" ? "latest" : path.slice(1);
    if (key !== "latest" && !/^\d{4}-\d{2}-\d{2}$/.test(key)) return jsonResponse({ error: "not found" }, 404);
    const value = await env.FX.get(key);
    return value ? jsonResponse(value) : jsonResponse({ error: "not found" }, 404);
  },
};
