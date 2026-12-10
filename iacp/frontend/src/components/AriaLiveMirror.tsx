import { useEffect, useRef } from 'react';

/**
 * 全局读屏镜像。
 *
 * antd 的 message 通知默认没有 aria-live 语义，视障用户无法感知"上传失败"
 * 这类瞬时提示。这里监听 message 容器的 DOM 变化，把最新一条通知文本同步进
 * 一个视觉隐藏的 aria-live="assertive" 区域，供辅助技术播报。
 */
export default function AriaLiveMirror() {
  const liveRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const live = liveRef.current;
    // 组件渲染完成后 ref 必然已挂载，此防御分支在真实渲染路径下不可达
    /* v8 ignore next 2 */
    if (!live) return;
    let lastText = '';
    const observer = new MutationObserver(() => {
      const notices = document.querySelectorAll('.ant-message-notice-content');
      const text = (notices[notices.length - 1]?.textContent || '').trim();
      // 空表示消息已全部关闭；仅在出现新文本时写入，避免重复播报
      if (text && text !== lastText) {
        lastText = text;
        live.textContent = text;
      } else if (!text) {
        lastText = '';
        live.textContent = '';
      }
    });
    observer.observe(document.body, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, []);

  return (
    <div
      ref={liveRef}
      className="visually-hidden"
      role="alert"
      aria-live="assertive"
      aria-atomic="true"
      data-i18n-ignore
    />
  );
}
