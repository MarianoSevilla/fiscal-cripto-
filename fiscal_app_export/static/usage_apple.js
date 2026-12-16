/* Progressive enhancement: exclusive details; existing checkout boundary. */
(() => {
  'use strict';
  const pairs = [
    ['purchasedCard', 'purchaseHistory'], ['usedCard', 'usageHistory']
  ];
  for (const [cardId, panelId] of pairs) {
    const card = document.getElementById(cardId);
    if (!card) continue;
    card.addEventListener('click', event => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button !== 0) return;
      event.preventDefault();
      const open = card.getAttribute('aria-expanded') !== 'true';
      for (const [otherCard, otherPanel] of pairs) {
        const expanded = open && otherCard === cardId;
        document.getElementById(otherCard).setAttribute('aria-expanded', String(expanded));
        document.getElementById(otherPanel).hidden = !expanded;
      }
    });
  }

  const buttons = Array.from(document.querySelectorAll('button[data-package]:not(:disabled)'));
  if (!buttons.length) return;
  const feedback = document.getElementById('selection');
  const keys = new Map();
  let busy = false;
  for (const button of buttons) {
    button.addEventListener('click', async () => {
      if (busy) return;
      busy = true;
      buttons.forEach(b => b.disabled = true);
      feedback.hidden = false;
      feedback.textContent = 'Preparando el pago…';
      const pack = button.dataset.package;
      try {
        if (!keys.has(pack)) keys.set(pack, crypto.randomUUID());
        const tokenResponse = await fetch('/api/credits/csrf', {credentials: 'same-origin', cache: 'no-store'});
        if (!tokenResponse.ok) throw new Error('No se pudo verificar la sesión.');
        const token = await tokenResponse.json();
        if (!token.csrf_token) throw new Error('No se pudo verificar la sesión.');
        const response = await fetch('/api/credits/purchases/' + encodeURIComponent(pack), {
          method: 'POST', credentials: 'same-origin',
          headers: {'X-Credits-CSRF': token.csrf_token, 'Idempotency-Key': keys.get(pack)}
        });
        if (!response.ok) throw new Error('No se pudo preparar el pago.');
        const purchase = await response.json();
        const url = new URL(purchase.checkout_url);
        if (url.protocol !== 'https:' || url.hostname !== 'checkout.stripe.com' || url.port || url.username || url.password)
          throw new Error('Destino de pago no válido.');
        window.location.assign(url.href);
      } catch (_) {
        feedback.textContent = 'No se ha podido iniciar la compra. Comprueba tu saldo antes de reintentar.';
        buttons.forEach(b => b.disabled = false);
        busy = false;
      }
    });
  }
})();
