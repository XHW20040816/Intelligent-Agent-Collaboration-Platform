import { afterEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import React from 'react';
import { I18nProvider, useI18n } from '../i18n';
import { setDomLanguage } from '../i18nRuntime';

const tick = () => new Promise<void>((resolve) => setTimeout(resolve, 0));

function Probe() {
  const { lang, setLang, toggle, t } = useI18n();
  return React.createElement(
    'div',
    null,
    React.createElement('span', { 'data-testid': 'lang' }, lang),
    React.createElement('span', { 'data-testid': 'known' }, t('nav.dashboard')),
    React.createElement('span', { 'data-testid': 'fallback' }, t('missing.key', 'FB')),
    React.createElement('span', { 'data-testid': 'nofallback' }, t('missing.key')),
    React.createElement('button', { onClick: toggle }, 'toggle'),
    React.createElement('button', { onClick: () => setLang('en') }, 'set-en'),
  );
}

function renderProbe() {
  return render(React.createElement(I18nProvider, null, React.createElement(Probe)));
}

afterEach(() => {
  // 复位运行时语言与 observer，避免用例之间串扰
  setDomLanguage('zh');
  document.body.innerHTML = '';
  localStorage.clear();
});

describe('i18n.tsx Provider', () => {
  it('默认中文：写回 localStorage、设置 html lang 与标题', () => {
    renderProbe();
    expect(screen.getByTestId('lang')).toHaveTextContent('zh');
    expect(screen.getByTestId('known')).toHaveTextContent('仪表盘');
    expect(localStorage.getItem('iacp_lang')).toBe('zh');
    expect(document.documentElement.lang).toBe('zh-CN');
    expect(document.title).toContain('意图驱动');
  });

  it('toggle 在中文与英文之间切换，翻译与文档元信息同步更新', () => {
    renderProbe();
    fireEvent.click(screen.getByText('toggle'));
    expect(screen.getByTestId('lang')).toHaveTextContent('en');
    expect(screen.getByTestId('known')).toHaveTextContent('Dashboard');
    expect(localStorage.getItem('iacp_lang')).toBe('en');
    expect(document.documentElement.lang).toBe('en');
    expect(document.title).toContain('Intent-driven');
    fireEvent.click(screen.getByText('toggle'));
    expect(screen.getByTestId('lang')).toHaveTextContent('zh');
    expect(document.documentElement.lang).toBe('zh-CN');
    fireEvent.click(screen.getByText('toggle'));
    expect(screen.getByTestId('lang')).toHaveTextContent('en');
  });

  it('localStorage 中已保存 en 时以英文启动', () => {
    localStorage.setItem('iacp_lang', 'en');
    renderProbe();
    expect(screen.getByTestId('lang')).toHaveTextContent('en');
    expect(screen.getByTestId('known')).toHaveTextContent('Dashboard');
    expect(document.title).toContain('Intent-driven');
  });

  it('setLang 可直接指定语言', () => {
    renderProbe();
    fireEvent.click(screen.getByText('set-en'));
    expect(screen.getByTestId('lang')).toHaveTextContent('en');
  });

  it('缺失词条时依次回退 fallback 与 key', () => {
    renderProbe();
    expect(screen.getByTestId('fallback')).toHaveTextContent('FB');
    expect(screen.getByTestId('nofallback')).toHaveTextContent('missing.key');
  });

  it('在 Provider 外使用 useI18n 抛出明确错误', () => {
    const spy = vi.spyOn(console, 'error').mockImplementation(() => {});
    class Boundary extends React.Component<{ children: React.ReactNode }, { message?: string }> {
      state: { message?: string } = {};
      static getDerivedStateFromError(error: Error) {
        return { message: error.message };
      }
      render() {
        return this.state.message
          ? React.createElement('div', { 'data-testid': 'error' }, this.state.message)
          : this.props.children;
      }
    }
    function Orphan() {
      useI18n();
      return null;
    }
    render(React.createElement(Boundary, null, React.createElement(Orphan)));
    expect(screen.getByTestId('error')).toHaveTextContent('useI18n 必须在 I18nProvider 内使用');
    spy.mockRestore();
  });
});

describe('i18nRuntime.ts 全站文案翻译层', () => {
  it('直接词条、空白归一化词条与动态计数模式都能翻译', () => {
    document.body.innerHTML =
      '<p id="direct">保存</p><p id="compact">确 定</p><p id="pattern">共 7 个项目</p>' +
      '<p id="pattern2">3s 前</p><p id="miss">这段文案没有对应词条</p><p id="ascii">hello</p>';
    setDomLanguage('en');
    expect(document.getElementById('direct')?.textContent).toBe('Save');
    expect(document.getElementById('compact')?.textContent).toBe('OK');
    expect(document.getElementById('pattern')?.textContent).toBe('7 projects in total');
    expect(document.getElementById('pattern2')?.textContent).toBe('3s ago');
    expect(document.getElementById('miss')?.textContent).toBe('这段文案没有对应词条');
    expect(document.getElementById('ascii')?.textContent).toBe('hello');
  });

  it('忽略 data-i18n-ignore、pre/script/style 与 monaco 编辑器', () => {
    document.body.innerHTML =
      '<div data-i18n-ignore id="skip">保存</div><pre id="pre">保存</pre>' +
      '<script id="script">保存</script><style id="style">保存</style>' +
      '<div class="monaco-editor" id="monaco"><span>保存</span></div><p id="ok">保存</p>';
    setDomLanguage('en');
    expect(document.getElementById('skip')?.textContent).toBe('保存');
    expect(document.getElementById('pre')?.textContent).toBe('保存');
    expect(document.getElementById('script')?.textContent).toBe('保存');
    expect(document.getElementById('style')?.textContent).toBe('保存');
    expect(document.getElementById('monaco')?.textContent).toBe('保存');
    expect(document.getElementById('ok')?.textContent).toBe('Save');
  });

  it('注释节点与非元素变更根会被安全跳过', async () => {
    setDomLanguage('en');
    const box = document.createElement('div');
    box.innerHTML = '<span>保存</span>';
    document.body.appendChild(box);
    const comment = document.createComment('保存');
    document.body.appendChild(comment);
    await tick();
    comment.nodeValue = '更新后的注释';
    await tick();
    expect(box.textContent).toBe('Save');
  });

  it('忽略容器内的属性变更不会翻译', async () => {
    document.body.innerHTML =
      '<div data-i18n-ignore><input id="skip-input" placeholder="保存" /></div>';
    setDomLanguage('en');
    const input = document.getElementById('skip-input');
    input?.setAttribute('placeholder', '取消');
    await tick();
    expect(input?.getAttribute('placeholder')).toBe('取消');
  });

  it('属性翻译覆盖 placeholder/title/aria-label/alt，并在切回中文时恢复原文', () => {
    document.body.innerHTML =
      '<input id="input" placeholder="保存" title="取消" aria-label="确定" alt="详情" />' +
      '<input id="blank" placeholder="" />' +
      '<input id="ascii" placeholder="hello" />' +
      '<input id="unknown" placeholder="无此词条" />';
    setDomLanguage('en');
    const input = document.getElementById('input');
    expect(input?.getAttribute('placeholder')).toBe('Save');
    expect(input?.getAttribute('title')).toBe('Cancel');
    expect(input?.getAttribute('aria-label')).toBe('OK');
    expect(input?.getAttribute('alt')).toBe('Details');
    expect(document.getElementById('unknown')?.getAttribute('placeholder')).toBe('无此词条');

    // 属性被改回中文后再扫一次：originals 已存在，仍能重新翻译
    input?.setAttribute('placeholder', '保存');
    // 空值与纯 ASCII 属性直接跳过
    document.getElementById('blank')?.setAttribute('placeholder', '');
    document.getElementById('ascii')?.setAttribute('placeholder', 'hello');
    return tick().then(() => {
      expect(input?.getAttribute('placeholder')).toBe('Save');
      setDomLanguage('zh');
      expect(input?.getAttribute('placeholder')).toBe('保存');
      expect(input?.getAttribute('title')).toBe('取消');
      expect(input?.getAttribute('aria-label')).toBe('确定');
      expect(input?.getAttribute('alt')).toBe('详情');
    });
  });

  it('文本节点恢复为中文后会再次翻译（originals 命中分支）', async () => {
    document.body.innerHTML = '<div id="box">保存</div>';
    setDomLanguage('en');
    const box = document.getElementById('box');
    const textNode = box?.firstChild as Text;
    expect(box?.textContent).toBe('Save');
    textNode.nodeValue = '保存';
    await tick();
    expect(box?.textContent).toBe('Save');
  });

  it('英文下同一批 mutation 合并处理；切回中文前已排队的 flush 直接放弃', async () => {
    setDomLanguage('en');
    document.body.innerHTML = '<div id="box">保存</div>';
    // MutationObserver 回调先于这里的微任务执行，flush 微任务排在其后，
    // 此时语言已切回中文，flush 应直接返回、不改写 DOM
    queueMicrotask(() => setDomLanguage('zh'));
    await tick();
    expect(document.getElementById('box')?.textContent).toBe('保存');
  });

  it('中文模式下不翻译（observer 已断开）', async () => {
    setDomLanguage('zh');
    document.body.innerHTML = '<div id="box">保存</div>';
    await tick();
    expect(document.getElementById('box')?.textContent).toBe('保存');
  });

  it('重复开启英文不会重复创建 observer', () => {
    document.body.innerHTML = '<div>保存</div>';
    setDomLanguage('en');
    setDomLanguage('en');
    expect(document.body.textContent).toBe('Save');
  });

  it('被翻译节点超过 5000 时剔除游离节点（文本与属性两条路径）', async () => {
    const chunk = Array.from(
      { length: 5001 },
      (_, i) => `<div><span>保存</span><input placeholder="取消" id="i${i}" /></div>`,
    ).join('');
    document.body.innerHTML = chunk;
    setDomLanguage('en');
    expect(document.body.textContent).toContain('Save');
    // 追加一次变更触发 flush，进而执行 pruneDetached 的清理分支
    const extra = document.createElement('div');
    extra.textContent = '确定';
    document.body.appendChild(extra);
    await tick();
    expect(extra.textContent).toBe('OK');
    expect(document.getElementById('i0')?.getAttribute('placeholder')).toBe('Cancel');
  });
});
