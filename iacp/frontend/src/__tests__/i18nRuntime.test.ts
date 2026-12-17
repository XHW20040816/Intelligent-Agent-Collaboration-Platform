import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { setDomLanguage } from '../i18nRuntime';

// jsdom 的 MutationObserver 回调走微任务，setTimeout 宏任务边界保证已派发；
// 运行时的翻译 flush 也是微任务（不依赖渲染帧），宏任务边界后必然已完成
const tick = () => new Promise<void>((resolve) => setTimeout(resolve, 0));

beforeEach(() => {
  document.body.innerHTML = '';
});

afterEach(() => {
  // 切回中文断开 observer 并复位模块级状态，避免测试间串扰
  setDomLanguage('zh');
  document.body.innerHTML = '';
});

describe('i18n 运行时 MutationObserver 的微任务合并扫描', () => {
  it('mutation 之后不依赖渲染帧即完成翻译（headless CI 无 rAF 也生效）', async () => {
    // 打桩证明翻译不经过 requestAnimationFrame
    const rafSpy = vi.spyOn(window, 'requestAnimationFrame');
    setDomLanguage('en');
    expect(rafSpy).not.toHaveBeenCalled(); // 开启英文时的初始 walk 不经 rAF

    document.body.innerHTML = '<div>共 1 个项目</div>';
    await tick();
    expect(document.body.textContent).toContain('1 projects in total');
    expect(rafSpy).not.toHaveBeenCalled();
    rafSpy.mockRestore();
  });

  it('同一批次内多次变更合并为一次扫描，且只扫变更根元素', async () => {
    document.body.innerHTML =
      '<section id="s1"><div>共 1 个项目</div></section>' +
      '<section id="s2"><div>共 9 个项目</div></section>';
    setDomLanguage('en'); // 初始全量 walk 已覆盖两段文案
    expect(document.body.textContent).toContain('1 projects in total');

    const walkerSpy = vi.spyOn(document, 'createTreeWalker');
    // 同一批次（同一宏任务）内改两处：只触发一次 flush
    const s1 = document.querySelector('#s1');
    const s2 = document.querySelector('#s2');
    if (!s1 || !s2) throw new Error('missing fixtures');
    const a = document.createElement('div');
    a.textContent = '共 3 个项目';
    s1.appendChild(a);
    const b = document.createElement('div');
    b.textContent = '共 2 个项目';
    s2.appendChild(b);
    await tick();

    // 一次 flush 只产生两次树遍历（s1、s2 两个变更根），不是全量 body
    expect(walkerSpy).toHaveBeenCalledTimes(2);
    const roots = walkerSpy.mock.calls.map((c) => c[0]);
    expect(roots).toContain(s1);
    expect(roots).toContain(s2);
    expect(document.body.textContent).toContain('3 projects in total');
    expect(document.body.textContent).toContain('2 projects in total');
    walkerSpy.mockRestore();
  });
});
