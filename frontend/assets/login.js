(() => {
  "use strict";

  const form = document.getElementById("loginForm");
  const username = document.getElementById("username");
  const password = document.getElementById("password");
  const code = document.getElementById("captchaCode");
  const image = document.getElementById("captchaImage");
  const status = document.getElementById("captchaStatus");
  const help = document.getElementById("captchaHelp");
  const refresh = document.getElementById("captchaRefresh");
  const submit = form.querySelector('[type="submit"]');
  const error = document.getElementById("loginError");

  let captchaId;
  let imageReady = false;
  let pending = false;
  let retryAt = 0;
  let expiryTimer;

  function updateControls() {
    const locked = pending || Date.now() < retryAt;
    refresh.disabled = locked;
    code.disabled = locked || !imageReady;
    submit.disabled = code.disabled;
  }

  function retrySeconds(response) {
    const retryAfter = response.headers.get("Retry-After") || "";
    const seconds = /^\d+$/.test(retryAfter) ? Number(retryAfter)
      : Math.ceil((Date.parse(retryAfter) - Date.now()) / 1000);
    return Number.isFinite(seconds) && seconds > 0 ? seconds : 0;
  }

  function postponeRetry(seconds, callback) {
    retryAt = Date.now() + 1000 * (seconds || 1);
    function waitForRetry() {
      const remaining = retryAt - Date.now();
      if (remaining > 0) {
        window.setTimeout(waitForRetry, Math.min(remaining, 2147483647));
        return;
      }
      updateControls();
      callback?.();
    }
    waitForRetry();
  }

  function postJson(url, data) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-DeepSearch-Login": "1" },
      body: JSON.stringify(data),
      redirect: "manual",
      cache: "no-store",
    });
  }

  async function refreshCaptcha() {
    if (pending || Date.now() < retryAt) return;
    pending = true;
    window.clearTimeout(expiryTimer);
    imageReady = false;
    image.hidden = true;
    image.removeAttribute("src");
    code.value = "";
    status.textContent = "正在加载验证码…";
    updateControls();

    try {
      const response = await postJson("/auth/captcha", { previous_id: captchaId });
      if (response.status === 429) {
        const seconds = retrySeconds(response);
        status.textContent = seconds ? "请在 " + seconds + " 秒后换一张。" : "请稍后换一张。";
        postponeRetry(seconds, () => {
          status.textContent = "请换一张验证码。";
        });
        return;
      }
      if (!response.ok) throw new Error("CAPTCHA request failed");

      const challenge = await response.json();
      const { imageUrl, expiresIn, length } = challenge;
      if (typeof challenge.captchaId !== "string" || !challenge.captchaId ||
          typeof imageUrl !== "string" || !/^data:image\/png;base64,[A-Za-z0-9+/]+=*$/.test(imageUrl) ||
          !Number.isInteger(expiresIn) || expiresIn < 1 || expiresIn > 600 ||
          !Number.isInteger(length) || length < 4 || length > 8) {
        throw new Error("Invalid CAPTCHA response");
      }
      captchaId = challenge.captchaId;
      image.src = imageUrl;
      await image.decode();
      imageReady = true;
      image.hidden = false;
      status.textContent = "";
      code.minLength = length;
      code.maxLength = length;
      const duration = expiresIn % 60 === 0 ? (expiresIn / 60) + " 分钟" : expiresIn + " 秒";
      help.textContent = duration + "内有效，不区分大小写";
      expiryTimer = window.setTimeout(() => {
        imageReady = false;
        image.hidden = true;
        code.value = "";
        status.textContent = "验证码已过期，请换一张。";
        updateControls();
      }, expiresIn * 1000);
    } catch {
      status.textContent = "无法加载验证码，请换一张。";
    } finally {
      pending = false;
      updateControls();
    }
  }

  refresh.addEventListener("click", refreshCaptcha);

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (pending || !imageReady || Date.now() < retryAt || !form.reportValidity()) return;

    const data = { username: username.value, password: password.value, captcha_id: captchaId, captcha_code: code.value };
    pending = true;
    updateControls();
    submit.textContent = "正在登录…";
    error.hidden = true;
    let signedIn = false;
    let throttled = false;
    try {
      const response = await postJson("/auth/login", data);
      if (response.ok && (await response.json()).ok === true) {
        signedIn = true;
        window.location.replace("/");
        return;
      }

      let message = "暂时无法登录，请稍后重试。";
      if (response.status === 400) {
        const result = await response.json().catch(() => null);
        if (result?.code === "CAPTCHA_INVALID") message = "验证码错误或已过期，请重新输入。";
      }
      if (response.status === 401) message = "用户名或密码错误。";
      if (response.status === 429) {
        throttled = true;
        const seconds = retrySeconds(response);
        message = seconds ? "尝试次数过多，请在 " + seconds + " 秒后重试。" : "尝试次数过多，请稍后重试。";
        postponeRetry(seconds, refreshCaptcha);
      }
      error.textContent = message;
      error.hidden = false;
    } catch {
      error.textContent = "暂时无法登录，请稍后重试。";
      error.hidden = false;
    } finally {
      password.value = "";
      if (!signedIn) {
        window.clearTimeout(expiryTimer);
        pending = false;
        imageReady = false;
        image.hidden = true;
        code.value = "";
        submit.textContent = "登录";
        password.focus();
        if (throttled) {
          status.textContent = "请稍后重试。";
          updateControls();
        } else {
          await refreshCaptcha();
        }
      }
    }
  });

  refreshCaptcha();
})();
