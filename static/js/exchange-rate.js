window.ExchangeRate = (function () {
  const CACHE_KEY = "usd_khr_rate_v1";
  let currentRate = 4100;

  async function load() {
    try {
      const cached = sessionStorage.getItem(CACHE_KEY);
      if (cached) {
        const parsed = JSON.parse(cached);
        if (parsed && parsed.rate) {
          currentRate = Number(parsed.rate);
          return currentRate;
        }
      }
      const res = await fetch("/api/exchange-rate");
      if (!res.ok) return currentRate;
      const data = await res.json();
      if (data && data.rate) {
        currentRate = Number(data.rate);
        sessionStorage.setItem(CACHE_KEY, JSON.stringify({ rate: currentRate }));
      }
    } catch {
      // Keep fallback 4100
    }
    return currentRate;
  }

  function formatKHR(usdAmount) {
    const khr = Math.round((Number(usdAmount) || 0) * currentRate);
    return `${khr.toLocaleString("en-US")} ៛`;
  }

  function getRate() {
    return currentRate;
  }

  return { load, formatKHR, getRate };
})();