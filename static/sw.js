/* Adega — service worker mínimo do caixa: SÓ notificações push.
   Sem cache de tela de propósito (caixa sempre busca o servidor,
   nada de pedido velho preso em cache). */
self.addEventListener("install", function () {
  self.skipWaiting();
});

self.addEventListener("activate", function (event) {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("push", function (event) {
  var dados = {};
  try {
    dados = event.data ? event.data.json() : {};
  } catch (e) {
    dados = { body: event.data ? event.data.text() : "" };
  }
  var titulo = dados.title || "🍺 Adega";
  var opcoes = {
    body: dados.body || "Tem novidade no caixa.",
    icon: dados.icon || "/static/img/capa.jpg",
    badge: "/static/img/capa.jpg",
    tag: dados.tag || "adega",
    renotify: true,
    vibrate: [200, 100, 200],
    data: { url: dados.url || "/caixa" }
  };
  event.waitUntil(self.registration.showNotification(titulo, opcoes));
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  var destino = (event.notification.data &&
                 event.notification.data.url) || "/caixa";
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true })
      .then(function (janelas) {
        for (var i = 0; i < janelas.length; i++) {
          var janela = janelas[i];
          if (new URL(janela.url).origin === self.location.origin &&
              "focus" in janela) {
            if ("navigate" in janela) {
              return janela.navigate(destino).then(function (j) {
                return (j || janela).focus();
              });
            }
            return janela.focus();
          }
        }
        return self.clients.openWindow(destino);
      })
  );
});

/* O serviço de push trocou a assinatura deste aparelho: refaz com a
   mesma chave e avisa o servidor (precisa do dono logado; se a sessão
   tiver caído, o botão no caixa reativa na mão). */
self.addEventListener("pushsubscriptionchange", function (event) {
  var chave = event.oldSubscription &&
    event.oldSubscription.options &&
    event.oldSubscription.options.applicationServerKey;
  if (!chave) return;
  event.waitUntil(
    self.registration.pushManager
      .subscribe({ userVisibleOnly: true, applicationServerKey: chave })
      .then(function (assinatura) {
        return fetch("/api/push/subscribe", {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ subscription: assinatura.toJSON() })
        });
      })
      .catch(function () { /* reativa pelo botão no caixa */ })
  );
});
