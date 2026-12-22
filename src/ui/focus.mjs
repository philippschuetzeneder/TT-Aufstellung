/**
 * The pages rebuild their HTML after every change. Without this, keyboard and screen
 * reader users would be thrown back to the top of the page after each step.
 */
const waiting = new WeakMap();

function describe(element) {
  const own = [...element.attributes]
    .filter((a) => a.name.startsWith('data-') || a.name === 'id' || a.name === 'name' || (a.name === 'value' && element.type === 'radio'))
    .map((a) => `[${a.name}="${CSS.escape(a.value)}"]`)
    .join('');
  if (own) return element.tagName.toLowerCase() + own;
  const parent = element.parentElement?.closest('[data-collapse]');
  return parent ? `[data-collapse="${CSS.escape(parent.dataset.collapse)}"] > ${element.tagName.toLowerCase()}` : '';
}

/** Run ``update`` (which replaces the content of ``host``) and put the focus back. */
export function keepFocus(host, update) {
  const before = document.activeElement;
  if (before && before !== host && host.contains(before)) waiting.set(host, describe(before));
  else if (before && before !== document.body) waiting.delete(host);
  update();
  const selector = waiting.get(host);
  if (!selector || (document.activeElement && document.activeElement !== document.body)) return;
  const next = host.querySelector(selector);
  // A control that is disabled while something loads gets the focus after the next update.
  if (next && !next.disabled) {
    next.focus({ preventScroll: true });
    waiting.delete(host);
  }
}
