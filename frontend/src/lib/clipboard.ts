/**
 * 复制纯文本到剪贴板。
 *
 * 优先用异步剪贴板 API（https / localhost 可用）；内网 http 或权限被拒时
 * 回退到隐藏 textarea + execCommand('copy')，避免按钮点了没反应。
 * 返回是否复制成功，调用方据此决定提示文案。
 */
export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    /* 落到下面的兜底实现 */
  }
  try {
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.top = '-1000px';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(area);
    return ok;
  } catch {
    return false;
  }
}
