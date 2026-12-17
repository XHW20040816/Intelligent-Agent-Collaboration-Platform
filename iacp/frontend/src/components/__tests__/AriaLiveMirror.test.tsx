import { describe, expect, it } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import AriaLiveMirror from '../AriaLiveMirror';

function appendNotice(text: string) {
  const notice = document.createElement('div');
  notice.className = 'ant-message-notice-content';
  notice.textContent = text;
  document.body.appendChild(notice);
  return notice;
}

describe('AriaLiveMirror', () => {
  it('渲染隐藏的 assertive 播报区', () => {
    render(<AriaLiveMirror />);
    const live = screen.getByRole('alert');
    expect(live).toHaveAttribute('aria-live', 'assertive');
    expect(live).toHaveAttribute('aria-atomic', 'true');
    expect(live).toHaveClass('visually-hidden');
  });

  it('同步最新通知文本，忽略重复文本，并在通知清空后清空播报区', async () => {
    render(<AriaLiveMirror />);
    const live = screen.getByRole('alert');

    const first = appendNotice('上传失败');
    await waitFor(() => expect(live).toHaveTextContent('上传失败'));

    // 相同文本再次出现：不应重复写入
    const duplicate = appendNotice('上传失败');
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(live).toHaveTextContent('上传失败');

    first.remove();
    duplicate.remove();
    await waitFor(() => expect(live.textContent).toBe(''));

    appendNotice('保存成功');
    await waitFor(() => expect(live).toHaveTextContent('保存成功'));
  });
});
