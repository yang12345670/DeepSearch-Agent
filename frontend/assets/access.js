(() => {
  "use strict";

  const config = window.DEEPSEARCH_CONFIG;
  const publicAccess = config?.publicAccess === true;
  const nativeAuth = publicAccess && config.authMode === "password";
  const session = nativeAuth ? new AbortController() : null;

  function storageKey(key) {
    return publicAccess ? key + ":" + config.userId : key;
  }

  window.DeepSearchAccess = { storageKey, sessionSignal: session?.signal };
  if (!publicAccess) return;

  const account = document.getElementById("accessAccount");
  const logout = document.getElementById("accessLogout");
  const notice = document.getElementById("accessNotice");
  document.getElementById("accessEmail").textContent = (nativeAuth ? config.username : config.email);
  const logoutPath = config.logoutUrl;
  if (logoutPath === "/cdn-cgi/access/logout" || logoutPath === "/ngrok/logout") {
    logout.href = logoutPath;
    logout.hidden = false;
  }
  account.hidden = false;

  const nativeFetch = window.fetch.bind(window);
  let accessFailure;
  let expiryTimer;

  function endNativeSession() {
    if (session.signal.aborted) return;
    clearTimeout(expiryTimer);
    session.abort();
    document.querySelector("main").hidden = true;
    document.querySelectorAll("dialog").forEach(dialog => {
      if (dialog.open) dialog.close();
      dialog.replaceChildren();
    });
    document.querySelector("main").before(notice);
    window.dispatchEvent(new Event("deepsearch:access-ended"));
  }

  function authenticationError(failure) {
    if (!accessFailure || failure === "account-changed") accessFailure = failure;
    const accountChanged = accessFailure === "account-changed";
    if (accountChanged) {
      notice.querySelector("span").textContent = "登录账号已切换。";
      notice.querySelector("a").textContent = "重新打开页面";
    }
    if (nativeAuth) {
      endNativeSession();
    } else {
      const dialog = document.querySelector("dialog[open]");
      if (dialog && notice.parentElement !== dialog) {
        dialog.prepend(notice);
        dialog.addEventListener("close", () => account.parentElement.after(notice), { once: true });
      }
    }
    notice.hidden = false;
    const error = new Error(accountChanged
      ? "登录账号已切换。请重新打开页面后继续。"
      : "登录已过期。请重新登录后继续。");
    // A sign-in error keeps the page's edit-conflict handlers from treating this as a revision conflict.
    error.status = 401;
    return error;
  }

  // The chat, Wiki and preferences share this interception for same-origin API requests.
  window.fetch = async function (input, options) {
    const request = input instanceof Request ? input : null;
    const url = new URL(request ? request.url : input, window.location.href);
    if (url.origin !== window.location.origin || !/^\/(chat|tasks|memory|knowledge|artifacts|auth)(\/|$)/.test(url.pathname)) {
      return nativeFetch(input, options);
    }
    if (accessFailure) throw authenticationError(accessFailure);

    const headers = new Headers(options?.headers ?? request?.headers);
    headers.set("X-DeepSearch-User", config.userId);
    const method = (options?.method ?? request?.method ?? "GET").toUpperCase();
    if (nativeAuth && !["GET", "HEAD", "OPTIONS"].includes(method)) {
      headers.set("X-DeepSearch-CSRF", config.csrfToken);
    }

    // Login redirects can go cross-origin, where fetch cannot read the resulting page.
    const response = await nativeFetch(input, { ...options, headers, redirect: "manual" });
    if (nativeAuth && accessFailure) throw authenticationError(accessFailure);
    if (response.status === 409 && response.headers.get("X-DeepSearch-Account-Changed") === "true") {
      throw authenticationError("account-changed");
    }
    const contentType = response.headers.get("Content-Type") || "";
    if (response.status === 401 || response.type === "opaqueredirect" ||
        (response.ok && contentType.toLowerCase().startsWith("text/html"))) {
      throw authenticationError("expired");
    }
    if (response.status === 429) {
      const retryAfter = response.headers.get("Retry-After") || "";
      const seconds = /^\d+$/.test(retryAfter) ? Number(retryAfter)
        : Math.ceil((Date.parse(retryAfter) - Date.now()) / 1000);
      const error = new Error(seconds > 0 ? "请求过多，请在 " + seconds + " 秒后重试。" : "请求过多，请稍后重试。");
      error.status = 429;
      throw error;
    }
    return response;
  };

  if (!nativeAuth) return;

  notice.querySelector("a").href = "/login";
  const nativeLogout = document.getElementById("nativeLogout");
  const logoutError = document.getElementById("logoutError");
  nativeLogout.hidden = false;
  nativeLogout.addEventListener("click", async () => {
    nativeLogout.disabled = true;
    logoutError.hidden = true;
    try {
      const response = await window.fetch("/auth/logout", { method: "POST", cache: "no-store" });
      if (!response.ok || (await response.json()).ok !== true) throw new Error();
      accessFailure = "expired";
      endNativeSession();
      window.location.replace("/login");
    } catch (error) {
      if (error.status === 401) return;
      logoutError.textContent = error.status === 429 ? error.message : "暂时无法退出，请稍后重试。";
      logoutError.hidden = false;
    } finally {
      if (!accessFailure) nativeLogout.disabled = false;
    }
  });

  const expiresAt = typeof config.sessionExpiresAt === "number"
    ? config.sessionExpiresAt * 1000 : Date.parse(config.sessionExpiresAt);
  if (Number.isFinite(expiresAt)) {
    expiryTimer = window.setTimeout(() => authenticationError("expired"), Math.max(0, expiresAt - Date.now()));
  }

  window.addEventListener("pageshow", event => {
    if (event.persisted) window.location.reload();
  });
})();
