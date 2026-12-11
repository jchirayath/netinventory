/* =============================================================================
   analytics.js — the Google Analytics 4 tag for the NetInventory project page
   (netinventory.aspl.net, static, served by betty's Caddy).

   Property "NetInventory Website", web stream G-L69QFR33D4. Only this host reports.
   Same pattern as ~/code/golfhound deploy/web-landing/analytics.js, minus the
   cross-domain linker (there is no tagged sibling app).

   House rules (~/web/chirayath.com/analytics.js):
     1. only the production hostname reports (localhost and previews stay out);
     2. our own automation is skipped (WebDriver, headless Chrome, Lighthouse,
        uptime probes, bots) and so is `?noanalytics`;
     3. a prerendered page stays silent until the visitor actually opens it;
     4. Google Signals and ad personalization stay off.

   Privacy rules:
     * page_location / page_referrer are sent sanitized: origin + path, query
       dropped except utm_*, fragment dropped, ID/token/email-like path
       segments redacted. The automatic page_view is off (send_page_view:
       false; enhanced measurement is OFF for this stream in the GA admin) and
       one clean page_view is sent by hand, with a fixed page_title.
     * GA never loads on a URL that carries a token, code, OTP, invite or
       recovery marker.
     * No cookie banner (no ad features): Consent Mode is declared with
       analytics_storage granted and every ad signal denied.

   Loaded with <script src="/analytics.js" defer> in each page's <head>: a
   same-origin file, so the vhost CSP needs no 'unsafe-inline' (script-src
   adds only https://www.googletagmanager.com/gtag/).
   ============================================================================= */
(function () {
  'use strict';

  var ID = 'G-L69QFR33D4';
  var PROPERTIES = {
    'netinventory.aspl.net': ID   // betty (Caddy)
  };

  /* Fixed title on every hit, so document.title can never carry a name to GA. */
  var PAGE_TITLE = 'NetInventory';

  /* Secrets or personal data in the URL: never load GA on such a page. */
  var SENSITIVE_URL = /token|code=|(^|[^a-z])otp([^a-z]|$)|type=recovery|invite|reset-password|login-callback/i;
  var SENSITIVE_PATH = /^\/(auth|join|invite|enroll|forgot-password)(\/|$)/i;

  var host = String(location.hostname || '').toLowerCase();
  var id = Object.prototype.hasOwnProperty.call(PROPERTIES, host) ? PROPERTIES[host] : '';
  if (!id) return;

  var ua = navigator.userAgent || '';
  if (navigator.webdriver) return;
  if (/ChirayathCapture|Headless|Lighthouse|GTmetrix|PTST|Chrome-Lighthouse|bot|crawler|spider|slurp|probe|monitor|uptime|kuma|curl|wget|python-requests|PhantomJS|Puppeteer|Playwright/i.test(ua)) return;
  if (/[?&]noanalytics\b/.test(location.search)) return;

  var href = String(location.href || '');
  if (SENSITIVE_URL.test(href) || SENSITIVE_URL.test(safeDecode(href))) return;
  if (SENSITIVE_PATH.test(location.pathname || '')) return;

  /* Prerendered pages fire on speculative navigation the visitor may never
     make. Waiting for activation counts only the ones that become visits. */
  if (document.prerendering) {
    document.addEventListener('prerenderingchange', start, { once: true });
  } else {
    start();
  }

  function start() {
    var loc = cleanUrl(href);
    var ref = document.referrer ? cleanUrl(document.referrer) : '';

    window.dataLayer = window.dataLayer || [];
    window.gtag = function () { window.dataLayer.push(arguments); };
    window.gtag('consent', 'default', {
      analytics_storage: 'granted',   // no banner (no ad features)
      ad_storage: 'denied',
      ad_user_data: 'denied',
      ad_personalization: 'denied'
    });
    /* Global and BEFORE 'js' / before gtag.js is injected: a new stream's
       Google tag runs its own config at gtm.init, ahead of our 'config', and
       without a global send_page_view: false it sends an automatic page_view
       with the RAW URL. */
    window.gtag('set', { send_page_view: false, page_title: PAGE_TITLE, page_location: loc, page_referrer: ref });
    window.gtag('js', new Date());
    window.gtag('config', id, {
      send_page_view: false,
      allow_google_signals: false,
      allow_ad_personalization_signals: false
    });
    window.gtag('event', 'page_view', { page_title: PAGE_TITLE, page_location: loc, page_referrer: ref });

    /* Inject last, so everything above is queued before the tag runs. */
    var s = document.createElement('script');
    s.async = true;
    s.src = 'https://www.googletagmanager.com/gtag/js?id=' + id;
    document.head.appendChild(s);
  }

  /* origin + redacted path + utm_* only. Anything unparsable becomes ''. */
  function cleanUrl(raw) {
    try {
      var u = new URL(raw);
      var keep = [];
      u.searchParams.forEach(function (v, k) {
        if (/^utm_[a-z_]+$/i.test(k)) keep.push(encodeURIComponent(k) + '=' + encodeURIComponent(v));
      });
      return u.origin + redactPath(u.pathname) + (keep.length ? '?' + keep.join('&') : '');
    } catch (e) {
      return '';
    }
  }

  /* /join/<t> -> /join/:token; UUIDs, emails and digit-bearing or very long
     segments -> :id */
  function redactPath(p) {
    var parts = String(p || '').split('/');
    for (var i = 1; i < parts.length; i++) {
      var seg = parts[i];
      if (!seg) continue;
      if (i === 2 && /^(join|invite|enroll)$/i.test(parts[1])) parts[i] = ':token';
      else if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(seg)) parts[i] = ':id';
      else if (/@|%40/i.test(seg)) parts[i] = ':id';
      else if ((seg.length >= 6 && /\d/.test(seg)) || seg.length >= 24) parts[i] = ':id';
    }
    return parts.join('/');
  }

  function safeDecode(s) {
    try { return decodeURIComponent(s); } catch (e) { return s; }
  }
})();
