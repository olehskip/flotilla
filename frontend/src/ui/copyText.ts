/** Put text on the clipboard, including on HTTP pages without the Clipboard API. */
export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const focused = document.activeElement;
    const area = document.createElement('textarea');
    area.value = text;
    area.style.position = 'fixed';
    area.style.opacity = '0';
    area.tabIndex = -1;
    const copy = (event: ClipboardEvent) => {
      if (!event.clipboardData) return;
      event.clipboardData.setData('text/plain', text);
      event.preventDefault();
    };
    document.body.append(area);
    document.addEventListener('copy', copy, { once: true });
    try {
      area.select();
      return document.execCommand('copy');
    } catch {
      return false;
    } finally {
      document.removeEventListener('copy', copy);
      area.remove();
      if (focused instanceof HTMLElement) focused.focus({ preventScroll: true });
    }
  }
}
