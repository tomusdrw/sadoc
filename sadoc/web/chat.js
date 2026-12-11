/* Each editor reads its transcript from Sadoc. Only pending turns need polling. */
(() => {
  "use strict";

  function connect({request, render, status, controls, attached}) {
    let timer;
    let sending = false;
    let pending = false;
    let sequence = 0;
    let version = "";
    let lastId = 0;
    let loaded = false;

    function poll() {
      clearTimeout(timer);
      timer = setTimeout(() => { if (attached()) refresh(); }, 1200);
    }

    async function refresh(body) {
      if (sending || (body && (!loaded || pending))) return false;
      const seq = ++sequence;
      clearTimeout(timer);
      sending = body !== undefined;
      controls(!loaded || sending || pending);
      try {
        const data = await request(body && {...body, after: lastId}, body ? "" : version);
        if (!attached() || seq !== sequence) return false;
        if (data?.unchanged && loaded) {
          if (pending) poll();
          return true;
        }
        if (!Array.isArray(data?.turns)) throw Error("Unexpected conversation response.");
        version = data.version || "";
        loaded = true;
        lastId = data.turns.at(-1)?.id || 0;
        pending = data.turns.some(turn => !turn.result && !turn.error);
        render(data.turns);
        status(pending ? "The agent is responding…" : "", false, pending);
        if (pending) poll();
        return true;
      } catch (error) {
        if (attached() && seq === sequence) {
          status(error.message, true);
          // A lost response can still mean the server accepted the turn.
          if (!error.status || error.status === 409 || error.status >= 500) poll();
        }
        return false;
      } finally {
        if (seq === sequence) {
          sending = false;
          if (attached()) controls(!loaded || pending);
        }
      }
    }
    return {refresh};
  }

  function keyboard(input, form, send) {
    input.addEventListener("keydown", event => {
      if (event.key !== "Enter" || event.shiftKey || event.altKey || event.isComposing || event.keyCode === 229) return;
      event.preventDefault();
      if (!event.repeat && !send.disabled) form.requestSubmit();
    });
  }

  window.SadocChat = {connect, keyboard};
})();
