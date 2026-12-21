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
 *      ③ 최신본의 etag / last-modified(둘 다 없으면 본문)가 기존 캐시와 다르면 ./index.html을 갱신하고,
 *         열려 있는 창들에 client.postMessage({ type: 'X6_SHELL_UPDATED' }) 로 알린다.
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

const CACHE = 'x6-ski-v3';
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

/* 기존 캐시 응답과 새 응답이 실제로 다른지 — etag → last-modified → 본문 순으로 비교 */
async function shellChanged(cached, fresh) {
  if (!cached) return true;
  try {
    const ce = cached.headers.get('etag');
    const fe = fresh.headers.get('etag');
    if (ce && fe) return ce !== fe;
    const cm = cached.headers.get('last-modified');
    const fm = fresh.headers.get('last-modified');
    if (cm && fm) return cm !== fm;
    const a = await cached.clone().text();
    const b = await fresh.clone().text();
    return a !== b;
  } catch (_) {
    return true;
  }
}

/* 열려 있는 창들에 "서버 화면이 캐시보다 새롭다"고 알린다 */
async function notifyShellUpdated() {
  try {
    const list = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    list.forEach((client) => {
      try { client.postMessage({ type: 'X6_SHELL_UPDATED' }); } catch (_) {}
    });
  } catch (_) {}
}

/* 화면 껍데기: 저장된 캐시를 즉시 반환하고, 서버 최신본 확인은 뒤에서 계속한다(SWR) */
async function handleShellRequest(event, req) {
  const cache = await caches.open(CACHE);
  let cached = null;
  try { cached = await cache.match(SHELL_KEY); } catch (_) {}
  const hadCache = !!cached;

  // ② 서버 최신본(no-store)을 받아 기존 캐시와 비교한다. 실패해도 화면에는 영향 없음.
  const freshP = fetch(new Request(req.url, { cache: 'no-store', credentials: 'same-origin' }))
    .then(async (res) => {
      if (!res || !res.ok || res.type !== 'basic') return res || null;
      let changed = false;
      try { changed = await shellChanged(cached, res); } catch (_) { changed = true; }
      // ③ 내용이 다르거나 처음 저장할 때만 캐시 갱신 → 다르면 열린 창들에 알림
      if (changed) {
        try { await cache.put(SHELL_KEY, res.clone()); } catch (_) {}
        if (hadCache) notifyShellUpdated();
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
