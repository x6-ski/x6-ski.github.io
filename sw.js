/* X6+ 스키장 웹캠 & 날씨 — PWA 서비스 워커
 *
 * 목적: 홈 화면에 "앱 설치"가 되도록 하고, 느린 회선/오프라인에서도
 * 화면 껍데기(index.html·아이콘·manifest)가 즉시 뜨게 하는 것.
 *
 * 원칙 (2026-12-21 x6-ski-v3 — 초반 접속 속도 개선)
 *  - 화면 껍데기(navigation·index.html·./)는 Stale-While-Revalidate:
 *      ① 캐시(./index.html)에 저장된 응답이 있으면 네트워크를 기다리지 않고 즉시 그 응답을 돌려준다(0ms 첫 화면).
 *      ② 동시에 event.waitUntil 로 백그라운드 fetch(new Request(req.url, { cache:'no-store', credentials:'same-origin' }))를 돌려
 *         서버 최신본을 받아 둔다. (브라우저 HTTP 캐시·SW 캐시를 모두 건너뛴다)
 *      ③ 최신본의 HTML 본문이 기존 캐시와 다르면 ./index.html을 갱신하고,
 *         (GitHub Pages 는 데이터 파일만 바뀐 재배포에도 index.html 의 etag·last-modified 를 새로 찍으므로 헤더는 비교하지 않는다)
 *         열려 있는 창들에 client.postMessage({ type: 'X6_SHELL_UPDATED', id, note, label, fallback }) 로 알린다.
 *         → 새 화면의 meta x6-update-id / x6-update-note 사유를 함께 보낸다. 같은 id 이거나 사유 meta 가 없으면
 *           fallback: true 와 id 'html-<hash>', note '화면 구성이 조금 업데이트됐어요.' 로 보낸다.
 *         → 화면은 🔄 버튼 점 배지·토스트로만 알려 방해하지 않고, 다음 열기부터 캐시된 새 화면이 즉시 뜬다.
 *      ④ 캐시가 전혀 없는 최초 방문일 때만 네트워크 응답을 기다려 반환한다.
 *    (2026-12-20: 앱이 전날 화면을 계속 보여준 문제 → 화면은 cache:'no-store' 로 항상 서버 최신본을 받게 했지만,
 *     응답이 끝날 때까지 화면이 뜨지 않아 초반 접속이 느렸다. 2026-12-21: 캐시 즉시 표시 + 뒤에서 최신 확인으로 개선)
 *  - 그 밖의 같은 출처 파일(맵 이미지 등)은 네트워크 우선, 실패 시 캐시로 대신한다.
 *  - 실시간 스트림(.m3u8 / .ts / .mp4 …)은 절대 캐시하지 않고 그대로 통과시킨다.
 *  - Open-Meteo 등 외부 API와 교차 출처(cross-origin) 요청은 가로채지 않는다.
 *  - 캐시 버전을 올리면(x6-ski-v3) activate 에서 이 앱의 옛 캐시(x6-ski-*)만 지운다.
 *    같은 출처의 다른 앱 캐시는 건드리지 않는다.
 */

const CACHE = 'x6-ski-v15';
const SHELL = ['./', './index.html', './manifest.webmanifest', './icon-192.png', './icon-512.png'];
const SHELL_KEY = './index.html';
const SCOPE_PATH = new URL('./', self.location.href).pathname;   // '/' 또는 '/x6-ski/'
const PAGE_PATH = SCOPE_PATH.endsWith('/') ? SCOPE_PATH + 'index.html' : SCOPE_PATH + '/index.html';

function isShellUrl(url) {
  const p = url.pathname;
  return p === SCOPE_PATH || p === PAGE_PATH;
}

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches
      .open(CACHE)
      // 한 파일이 없어도 설치 자체가 실패하지 않도록 개별로 담는다.
      // HTTP 캐시에 남은 옛 사본이 아니라 서버 최신본을 담는다.
      .then((cache) =>
        Promise.all(
          SHELL.map((url) =>
            fetch(new Request(url, { cache: 'no-store' }))
              .then((res) => (res && res.ok ? cache.put(url, res) : null))
              .catch(() => null)
          )
        )
      )
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((k) => k.indexOf('x6-ski-') === 0 && k !== CACHE)
            .map((k) => caches.delete(k))
        )
      )
      .then(() => self.clients.claim())
  );
});

function isStreamOrLive(url) {
  // 실시간 영상/세그먼트는 캐시 대상이 아니다.
  return /\.(m3u8|ts|mp4|m4s|aac)(\?|#|$)/i.test(url.pathname);
}

/* 기존 캐시 응답과 새 응답의 HTML 본문이 실제로 다른지 — 본문 텍스트만 비교한다.
   etag / last-modified 는 GitHub Pages 가 재배포마다 새로 찍어 본문이 그대로여도 바뀐 것처럼 보이므로 쓰지 않는다. */
async function shellChanged(cached, fresh) {
  if (!cached) return true;
  try {
    const a = await cached.clone().text();
    const b = await fresh.clone().text();
    return a !== b;
  } catch (_) {
    return true;
  }
}

const UPDATE_FALLBACK_NOTE = '화면 구성이 조금 업데이트됐어요.';

/* HTML entity 기본 디코딩 (meta content 에 &quot; 등이 들어갔을 때) */
function decodeHtmlEntities(s) {
  return String(s == null ? '' : s)
    .replace(/&quot;/g, '"')
    .replace(/&#34;/g, '"')
    .replace(/&#39;|&apos;/g, "'")
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&amp;/g, '&');
}

/* HTML 문자열에서 <meta name="x6-update-id|x6-update-note" content="..."> 를 추출한다 */
function readUpdateMeta(htmlText) {
  const text = String(htmlText == null ? '' : htmlText);
  function metaContent(name) {
    const tagRe = new RegExp('<meta\\b[^>]*\\bname=["\']' + name + '["\'][^>]*>', 'i');
    const m = tagRe.exec(text);
    if (!m) return '';
    const contentMatch = /\bcontent=["\']([^"\']*)["\']/i.exec(m[0]);
    return contentMatch ? decodeHtmlEntities(contentMatch[1]).trim() : '';
  }
  return { id: metaContent('x6-update-id'), note: metaContent('x6-update-note') };
}

/* 짧은 해시(id 뒤에 붙일 용도) — djb2 */
function simpleHash(text) {
  const str = String(text == null ? '' : text);
  let h = 5381;
  for (let i = 0; i < str.length; i++) h = ((h << 5) + h + str.charCodeAt(i)) | 0;
  return (h >>> 0).toString(36);
}

/* ISO 시각을 화면 표시용 KST '12/28(월) 19:15' 로 바꾼다 */
function shortKstLabel(iso) {
  const t = Date.parse(String(iso == null ? '' : iso));
  if (isNaN(t)) return '';
  const k = new Date(t + 9 * 60 * 60 * 1000);
  const wd = ['일', '월', '화', '수', '목', '금', '토'][k.getUTCDay()];
  const p = (n) => (n < 10 ? '0' : '') + n;
  return (k.getUTCMonth() + 1) + '/' + k.getUTCDate() + '(' + wd + ') ' + p(k.getUTCHours()) + ':' + p(k.getUTCMinutes());
}

/* 바뀐 HTML 의 업데이트 사유를 만든다.
   - fresh 에 새 x6-update-id 가 있고 cached 와 다르면 그 id 와 note(없으면 기본 문구), label(시각)
   - fresh 의 id 가 비었거나 cached 와 같으면(사유 meta 없이 본문만 바뀜) fallback: true, id 'html-<hash>' */
function buildShellUpdatePayload(cachedText, freshText) {
  const freshMeta = readUpdateMeta(freshText);
  const cachedMeta = readUpdateMeta(cachedText);
  if (freshMeta.id && freshMeta.id !== cachedMeta.id) {
    return {
      id: freshMeta.id,
      note: freshMeta.note || UPDATE_FALLBACK_NOTE,
      label: shortKstLabel(freshMeta.id),
      fallback: false,
    };
  }
  return {
    id: 'html-' + simpleHash(freshText),
    note: UPDATE_FALLBACK_NOTE,
    label: shortKstLabel(new Date().toISOString()),
    fallback: true,
  };
}

/* 열려 있는 창들에 "서버 화면이 캐시보다 새롭다"고 알린다 (새 화면의 업데이트 사유 payload 포함) */
async function notifyShellUpdated(payload) {
  try {
    const msg = Object.assign({ type: 'X6_SHELL_UPDATED' }, payload || {});
    const list = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    list.forEach((client) => {
      try { client.postMessage(msg); } catch (_) {}
    });
  } catch (_) {}
}

/* 화면 껍데기: 저장된 캐시를 즉시 반환하고, 서버 최신본 확인은 뒤에서 계속한다(SWR) */
async function handleShellRequest(event, req) {
  const cache = await caches.open(CACHE);
  let cached = null;
  try { cached = await cache.match(SHELL_KEY); } catch (_) {}
  const hadCache = !!cached;
  /* 브라우저에 돌려주는 cached 응답은 곧 본문이 소비된다. 소비된 응답은 clone() 이 실패하므로,
     백그라운드 최신본 비교·사유 추출이 늦게 실행돼도 읽을 수 있게 반환 전에 비교용 사본을 떠 둔다.
     (이 사본이 없으면 같은 HTML 인데도 매번 바뀐 것으로 오인해 빨간 점·토스트가 다시 뜬다) */
  let cachedCopy = null;
  try { cachedCopy = cached ? cached.clone() : null; } catch (_) { cachedCopy = null; }

  // ② 서버 최신본(no-store)을 받아 기존 캐시와 비교한다. 실패해도 화면에는 영향 없음.
  const freshP = fetch(new Request(req.url, { cache: 'no-store', credentials: 'same-origin' }))
    .then(async (res) => {
      if (!res || !res.ok || res.type !== 'basic') return res || null;
      let changed = false;
      try { changed = await shellChanged(cachedCopy || cached, res); } catch (_) { changed = true; }
      // ③ 내용이 다르거나 처음 저장할 때만 캐시 갱신 → 다르면 열린 창들에 사유와 함께 알림
      if (changed) {
        let payload = null;
        if (hadCache) {
          try {
            const a = cachedCopy ? await cachedCopy.clone().text() : '';
            const b = await res.clone().text();
            payload = buildShellUpdatePayload(a, b);
          } catch (_) {
            payload = {
              id: 'html-' + simpleHash(String(Date.now())),
              note: UPDATE_FALLBACK_NOTE,
              label: shortKstLabel(new Date().toISOString()),
              fallback: true,
            };
          }
        }
        try { await cache.put(SHELL_KEY, res.clone()); } catch (_) {}
        if (hadCache) await notifyShellUpdated(payload);
      }
      return res;
    })
    .catch(() => null);

  if (hadCache) {
    // ① 캐시가 있으면 즉시 반환, ② 최신본 확인은 waitUntil 로 백그라운드에서 계속
    event.waitUntil(freshP);
    return cached;
  }

  // ④ 캐시가 없는 최초 방문: 네트워크 응답을 기다려 반환(성공하면 위에서 캐시에 저장됨)
  const res = await freshP;
  if (res) return res;
  return new Response('오프라인입니다.', { status: 503, headers: { 'Content-Type': 'text/plain; charset=utf-8' } });
}

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;

  let url;
  try {
    url = new URL(req.url);
  } catch (_) {
    return;
  }

  // 우리 페이지(같은 출처)의 http(s)만 다룬다.
  // Open-Meteo·hls.js CDN·유튜브·스키장 영상 서버 등은 브라우저가 직접 가도록 둔다.
  if (url.origin !== self.location.origin) return;
  if (url.protocol !== 'https:' && url.protocol !== 'http:') return;
  if (isStreamOrLive(url)) return;
  // 동영상 부분 요청(Range)은 캐시에 넣지 않는다.
  if (req.headers.has('range')) return;

  // 화면 껍데기(navigation·index.html·./): Stale-While-Revalidate
  if (isShellUrl(url)) {
    event.respondWith(handleShellRequest(event, req));
    return;
  }

  // 그 밖의 같은 출처 파일(맵 이미지 등): 네트워크 우선, 실패 시 캐시
  event.respondWith(
    fetch(req)
      .then((res) => {
        if (res && res.ok && res.type === 'basic') {
          const copy = res.clone();
          caches.open(CACHE).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return res;
      })
      .catch(() =>
        caches.match(req, { ignoreSearch: true }).then((hit) => {
          if (hit) return hit;
          if (req.mode === 'navigate') return caches.match(SHELL_KEY);
          return Response.error();
        })
      )
  );
});
