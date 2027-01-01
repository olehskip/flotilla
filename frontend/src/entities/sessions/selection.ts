/** Resolve a range endpoint to its containing element, including element offsets. */
export const elementOf = (node: Node) =>
  node.nodeType === Node.ELEMENT_NODE ? (node as Element) : node.parentElement;

/** Reposition a selection action when the selection or its viewport moves. */
export function watchSelection(update: () => void, scroller: HTMLElement | Document) {
  const controller = new AbortController();
  document.addEventListener('selectionchange', update, controller);
  window.addEventListener('resize', update, controller);
  scroller.addEventListener('scroll', update, {
    signal: controller.signal,
    capture: scroller === document,
    passive: true,
  });
  return controller;
}
