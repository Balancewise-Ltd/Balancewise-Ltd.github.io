"use strict";
(() => {
  const FETCH_TIMEOUT_MS = 15_000;

  function normaliseInput(value) {
    return String(value ?? '')
      .normalize('NFC')
      .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, '')
      .trim();
  }

  function parseRetryAfterSeconds(response, body) {
    const headerVal = response?.headers?.get?.('Retry-After');
    if (headerVal) {
      const asInt = Number.parseInt(headerVal.trim(), 10);
      if (Number.isFinite(asInt) && asInt > 0 && /^\d+$/.test(headerVal.trim())) {
        return asInt;
      }
      const asDate = Date.parse(headerVal);
      if (!Number.isNaN(asDate)) {
        return Math.max(1, Math.ceil((asDate - Date.now()) / 1000));
      }
    }
    if (body && typeof body.retry_after === 'number' && Number.isFinite(body.retry_after) && body.retry_after > 0) {
      return Math.ceil(body.retry_after);
    }
    return null;
  }

  async function fetchWithTimeout(url, options = {}, timeoutMs = FETCH_TIMEOUT_MS) {
    const controller = new AbortController();
    const timerId = setTimeout(() => controller.abort(), timeoutMs);
    try {
      return await fetch(url, { ...options, signal: controller.signal });
    } catch (error) {
      if (error && (error.name === 'AbortError' || controller.signal.aborted)) {
        const timeoutError = new Error(
          'The request timed out after 15 seconds. Please try again or contact info@balancewises.io.'
        );
        timeoutError.code = 'ETIMEDOUT';
        throw timeoutError;
      }
      throw error;
    } finally {
      clearTimeout(timerId);
    }
  }

  const message = document.getElementById('unsubscribe-message');
  const button = document.getElementById('unsubscribe-confirm');
  const token = normaliseInput(new URLSearchParams(location.hash.slice(1)).get('token') || '');
  // A fragment keeps the signed opt-out token out of server logs and referrers.
  if (location.hash) history.replaceState(null, '', location.pathname);
  if (!token || token.length > 1024) {
    message.textContent = 'Open the unsubscribe link from your email, or change your email preferences in your account.';
    return;
  }
  message.textContent = 'Confirm below to stop the optional emails covered by this link. You do not need to sign in.';
  button.hidden = false;
  button.addEventListener('click', async () => {
    button.disabled = true;
    message.textContent = 'Saving your preference…';
    try {
      const response = await fetchWithTimeout('https://api-bscan.balancewises.io/api/email/unsubscribe', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        credentials: 'omit',
        referrerPolicy: 'no-referrer',
        body: JSON.stringify({ token })
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok) {
        if (response.status === 429) {
          const retrySeconds = parseRetryAfterSeconds(response, result);
          const waitPhrase = retrySeconds
            ? `Please wait ${retrySeconds} ${retrySeconds === 1 ? 'second' : 'seconds'} before trying again, or contact info@balancewises.io.`
            : 'Please wait a moment before trying again, or contact info@balancewises.io.';
          throw new Error(`Too many attempts. ${waitPhrase}`);
        }
        throw new Error(typeof result.detail === 'string' && result.detail
          ? result.detail
          : 'We could not save your preference. Try again or contact info@balancewises.io.');
      }
      message.textContent = result.message;
      button.hidden = true;
    } catch (error) {
      message.textContent = error.message || 'Connection failed. Try again or contact info@balancewises.io.';
      button.disabled = false;
    }
  });
})();
