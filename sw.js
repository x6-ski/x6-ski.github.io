/* X6+ 스키장 웹캠 & 날씨 — PWA 서비스 워커
 *
 * 목적은 하나: 홈 화면에 "앱 설치"가 되도록 하고, 느린 회선/오프라인에서도
 * 화면 껍데기(index.html·아이콘·manifest)가 뜨게 하는 것.
 *
 * 원칙
 *  - 네트워크 우선(network-first): 항상 네트워크를 먼저 시도하고, 실패했을 때만
 *    캐시로 대신한다. 그래서 새 배포가 바로 반영된다.
 *  - 화면 껍데기(navigation·index.html·./)는 cache: 'no-store' 로 받는다. 브라우저/HTTP
 *    캐시에 남은 예전 사본이 아니라 항상 서버 최신본을 쓰기 위해서다(2026-12-20:
 *    앱이 전날 12/19 11:10 화면을 계속 보여준 문제 수정). 실패 시에만 캐시로 대신한다.
 *  - 실시간 스트림(.m3u8 / .ts / .mp4)은 절대 캐시하지 않고 그대로 통과시킨다.
 *  - Open-Meteo 등 외부 API와 교차 출처(cross-origin) 요청은 가로채지 않는다.
 *  - 캐시 버전을 올리면(x6-ski-v2) activate 에서 이 앱의 옛 캐시(x6-ski-*)만 지운다.
 *    같은 출처의 다른 앱 캐시는 건드리지 않는다.
 */

const CACHE = 'x6-ski-v2';
const SHELL = ['./', './index.html', './manifest.webmanifest', './icon-192.png', './icon-512.png'];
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

  // 화면 껍데기(navigation·index.html·./)는 브라우저 HTTP 캐시를 건너뛰고 서버 최신본을 받는다.
  const isShell = isShellUrl(url);
  const net = isShell
    ? fetch(new Request(req.url, { cache: 'no-store', credentials: 'same-origin' }))
    : fetch(req);

  event.respondWith(
    net
      .then((res) => {
        if (res && res.ok && res.type === 'basic') {
          const copy = res.clone();
          const key = isShell ? './index.html' : req;
          caches.open(CACHE).then((cache) => cache.put(key, copy)).catch(() => {});
        }
        return res;
      })
      .catch(() =>
        caches.match(isShell ? './index.html' : req, { ignoreSearch: true }).then((hit) => {
          if (hit) return hit;
          if (req.mode === 'navigate') return caches.match('./index.html');
          return Response.error();
        })
      )
  );
});
