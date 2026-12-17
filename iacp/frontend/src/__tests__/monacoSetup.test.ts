import { describe, expect, it, vi } from 'vitest';

// vi.mock 工厂会被提升到 import 之前执行，worker 类与回调必须放在 hoisted 里
const mocks = vi.hoisted(() => {
  const mk = (name: string) =>
    class {
      readonly kind = name;
    };
  return {
    loaderConfig: vi.fn(),
    monaco: { editor: { create: vi.fn() } },
    EditorWorker: mk('editor'),
    JsonWorker: mk('json'),
    CssWorker: mk('css'),
    HtmlWorker: mk('html'),
    TsWorker: mk('ts'),
  };
});

vi.mock('monaco-editor/esm/vs/editor/editor.main.js', () => mocks.monaco);
vi.mock('@monaco-editor/react', () => ({ loader: { config: mocks.loaderConfig } }));
vi.mock('monaco-editor/esm/vs/editor/editor.worker?worker', () => ({
  default: mocks.EditorWorker,
}));
vi.mock('monaco-editor/esm/vs/language/json/json.worker?worker', () => ({
  default: mocks.JsonWorker,
}));
vi.mock('monaco-editor/esm/vs/language/css/css.worker?worker', () => ({
  default: mocks.CssWorker,
}));
vi.mock('monaco-editor/esm/vs/language/html/html.worker?worker', () => ({
  default: mocks.HtmlWorker,
}));
vi.mock('monaco-editor/esm/vs/language/typescript/ts.worker?worker', () => ({
  default: mocks.TsWorker,
}));

interface MonacoEnv {
  MonacoEnvironment: { getWorker: (workerId: string, label: string) => object };
}

describe('monacoSetup.ts', () => {
  it('向 loader 注入 monaco 实例，并按语言返回对应 worker', async () => {
    await import('../monacoSetup');

    expect(mocks.loaderConfig).toHaveBeenCalledWith({ monaco: mocks.monaco });

    const env = (self as unknown as MonacoEnv).MonacoEnvironment;
    expect(env.getWorker('w1', 'json')).toBeInstanceOf(mocks.JsonWorker);
    expect(env.getWorker('w1', 'css')).toBeInstanceOf(mocks.CssWorker);
    expect(env.getWorker('w1', 'scss')).toBeInstanceOf(mocks.CssWorker);
    expect(env.getWorker('w1', 'less')).toBeInstanceOf(mocks.CssWorker);
    expect(env.getWorker('w1', 'html')).toBeInstanceOf(mocks.HtmlWorker);
    expect(env.getWorker('w1', 'handlebars')).toBeInstanceOf(mocks.HtmlWorker);
    expect(env.getWorker('w1', 'razor')).toBeInstanceOf(mocks.HtmlWorker);
    expect(env.getWorker('w1', 'typescript')).toBeInstanceOf(mocks.TsWorker);
    expect(env.getWorker('w1', 'javascript')).toBeInstanceOf(mocks.TsWorker);
    // 其它语言（如 markdown/plaintext）走通用编辑器 worker
    expect(env.getWorker('w1', 'markdown')).toBeInstanceOf(mocks.EditorWorker);
  });
});
