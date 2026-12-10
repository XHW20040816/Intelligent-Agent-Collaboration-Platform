// Monaco worker 初始化：仅由 IdeEditor（懒加载路由）引入。
// 编辑器本体与 5 类语言 worker 合计数 MB，若在 main.tsx 全局引入，
// 首屏会在不进 IDE 的会话里也完整下载这批资源。
// 直接指向包内 ESM 入口（与 package.json 的 module 字段一致），
// 避免仅声明 module 字段、无 main/exports 的包在 SSR 场景下无法解析。
// @ts-expect-error 该入口没有 .d.ts，类型由 package.json 的 typings 提供
import * as monaco from 'monaco-editor/esm/vs/editor/editor.main.js';
import { loader } from '@monaco-editor/react';
import EditorWorker from 'monaco-editor/esm/vs/editor/editor.worker?worker';
import JsonWorker from 'monaco-editor/esm/vs/language/json/json.worker?worker';
import CssWorker from 'monaco-editor/esm/vs/language/css/css.worker?worker';
import HtmlWorker from 'monaco-editor/esm/vs/language/html/html.worker?worker';
import TsWorker from 'monaco-editor/esm/vs/language/typescript/ts.worker?worker';

self.MonacoEnvironment = {
  getWorker: (_workerId, label) => {
    switch (label) {
      case 'json':
        return new JsonWorker();
      case 'css':
      case 'scss':
      case 'less':
        return new CssWorker();
      case 'html':
      case 'handlebars':
      case 'razor':
        return new HtmlWorker();
      case 'typescript':
      case 'javascript':
        return new TsWorker();
      default:
        return new EditorWorker();
    }
  },
};
loader.config({ monaco });
