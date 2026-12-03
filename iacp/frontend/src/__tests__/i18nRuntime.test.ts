import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { setDomLanguage } from '../i18nRuntime';

// 手动控制 rAF 时序：桩只收集回调不执行，测试里显式 flush，
// 以此观察"多次 mutation 是否去重成一帧、一帧里扫了几个根"
let rafCallbacks: FrameRequestCallback[] = [];
let rafCalls = 0;

function flushRaf() {
  const callbacks = rafCallbacks;
  rafCallbacks = [];
  for (const cb of callbacks) cb(0);
}

// jsdom 的 MutationObserver 回调走微任务，setTimeout 宏任务边界保证已派发
const tick = () => new Promise<void>((resolve) => setTimeout(resolve, 0));

beforeEach(() => {
  document.body.innerHTML = '';
  rafCallbacks = [];
  rafCalls = 0;
  vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
    rafCalls += 1;
    rafCallbacks.push(cb);
    return rafCalls;
  });
});

afterEach(() => {
  // 切回中文断开 observer 并复位模块级状态，避免测试间串扰
  setDomLanguage('zh');
  flushRaf();
  vi.unstubAllGlobals();
  document.body.innerHTML = '';
});

describe('i18n 运行时 MutationObserver 的 rAF 合并扫描', () => {
  it('连续多次 mutation 合并为一次 rAF 扫描', async () => {
    setDomLanguage('en');
    expect(rafCalls).toBe(0); // 开启英文时的初始 walk 不经过 rAF

    // 三批变更分属三个宏任务（observer 回调各派发一次）
    document.body.innerHTML = '<div>共 1 个项目</div>';
    await tick();
    document.body.innerHTML = '<div>共 2 个项目</div>';
    await tick();
    document.body.innerHTML = '<div>共 3 个项目</div>';
    await tick();

    // 三批变更只请求了一帧：同一帧内的变更被去重
    expect(rafCalls).toBe(1);
    flushRaf();
    expect(document.body.textContent).toContain('3 projects in total');
  });

  it('一帧回调只扫描变更根元素，而不是全量 document.body', async () => {
    document.body.innerHTML =
      '<section id="s1"><div>共 1 个项目</div></section>' +
      '<section id="s2"><div>共 9 个项目</div></section>';
    setDomLanguage('en'); // 初始全量 walk 在打桩前完成
    const walkerSpy = vi.spyOn(document, 'createTreeWalker');

    // 只往 s2 里追加一个节点，s1 应完全不被重扫
    const inner = document.querySelector('#s2');
    if (!inner) throw new Error('missing #s2 fixture');
    const added = document.createElement('div');
    added.textContent = '共 2 个项目';
    inner.appendChild(added);
    await tick();

    expect(rafCalls).toBe(1);
    flushRaf();
    expect(walkerSpy).toHaveBeenCalledTimes(1);
    // 树遍历的根是被变更的 s2，而不是 document.body
    expect(walkerSpy.mock.calls[0]?.[0]).toBe(inner);
    walkerSpy.mockRestore();
  });
});
