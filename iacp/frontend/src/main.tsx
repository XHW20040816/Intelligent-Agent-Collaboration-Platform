/* eslint-disable react-refresh/only-export-components */
import React from 'react';
import ReactDOM from 'react-dom/client';
import * as monaco from 'monaco-editor';
import { loader } from '@monaco-editor/react';
import EditorWorker from 'monaco-editor/esm/vs/editor/editor.worker?worker';
import JsonWorker from 'monaco-editor/esm/vs/language/json/json.worker?worker';
import CssWorker from 'monaco-editor/esm/vs/language/css/css.worker?worker';
import HtmlWorker from 'monaco-editor/esm/vs/language/html/html.worker?worker';
import TsWorker from 'monaco-editor/esm/vs/language/typescript/ts.worker?worker';
import { BrowserRouter } from 'react-router-dom';
import { ConfigProvider, theme, App as AntApp } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import enUS from 'antd/locale/en_US';
import App from './App';
import { I18nProvider, useI18n } from './i18n';
import './index.css';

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

const THEME = {
  algorithm: theme.defaultAlgorithm,
  token: {
    colorPrimary: '#a9825f',
    colorInfo: '#a9825f',
    colorLink: '#a9825f',
    colorSuccess: '#7d8f69',
    colorWarning: '#b08a45',
    colorError: '#a5574a',
    colorTextBase: '#33302b',
    colorBgLayout: '#f5f0e4',
    colorBgContainer: '#fbf8f1',
    colorBorder: '#e0d8c5',
    colorBorderSecondary: '#e8e1d0',
    borderRadius: 6,
    fontFamily:
      "-apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', sans-serif",
    boxShadowTertiary: '0 1px 2px rgba(51, 48, 43, 0.04), 0 4px 16px rgba(51, 48, 43, 0.06)',
  },
  components: {
    Layout: {
      siderBg: 'transparent',
      headerBg: 'rgba(251, 248, 241, 0.9)',
      headerHeight: 64,
      headerPadding: '0 32px',
    },
    Menu: {
      darkItemBg: 'transparent',
      darkSubMenuItemBg: 'transparent',
      darkItemSelectedBg: 'rgba(169, 130, 95, 0.16)',
      darkItemSelectedColor: '#ecdfc4',
      darkItemColor: 'rgba(231, 220, 198, 0.68)',
      itemHeight: 44,
      itemMarginInline: 12,
      itemBorderRadius: 6,
    },
    Card: {
      borderRadiusLG: 10,
      colorBorderSecondary: '#e8e1d0',
      boxShadowTertiary: '0 1px 2px rgba(51, 48, 43, 0.04), 0 8px 24px rgba(51, 48, 43, 0.06)',
    },
    Table: {
      headerBg: '#f3eee2',
      headerColor: '#8f8677',
      headerSplitColor: 'transparent',
      rowHoverBg: '#f3ede0',
      borderColor: '#e4dcc9',
    },
    Tabs: {
      itemSelectedColor: '#a9825f',
      inkBarColor: '#a9825f',
      horizontalItemPadding: '10px 0',
    },
    Button: { borderRadius: 6, controlHeight: 36, fontWeight: 500 },
    Input: { borderRadius: 6 },
    Tag: { borderRadiusSM: 4 },
    Statistic: { titleFontSize: 13, contentFontSize: 28 },
    Modal: { borderRadiusLG: 10 },
  },
} as const;

/** antd 的日期、分页、空状态文案跟随语言；主题配置保持单一来源。 */
function Root() {
  const { lang } = useI18n();
  return (
    <ConfigProvider locale={lang === 'zh' ? zhCN : enUS} theme={THEME}>
      <AntApp>
        <BrowserRouter>
          <App />
        </BrowserRouter>
      </AntApp>
    </ConfigProvider>
  );
}

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <I18nProvider>
      <Root />
    </I18nProvider>
  </React.StrictMode>,
);
