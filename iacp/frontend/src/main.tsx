/* eslint-disable react-refresh/only-export-components */
import React from 'react';
import ReactDOM from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';
import { ConfigProvider, theme, App as AntApp } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import enUS from 'antd/locale/en_US';
import App from './App';
import { I18nProvider, useI18n } from './i18n';
import './index.css';

// Monaco 的 worker/loader 初始化已移至 src/monacoSetup.ts，由 IdeEditor
// 懒加载路由按需引入：编辑器与语言 worker 合计数 MB，不应拖慢首屏。

const THEME = {
  algorithm: theme.defaultAlgorithm,
  token: {
    colorPrimary: '#8a6540',
    colorInfo: '#8a6540',
    colorLink: '#8a6540',
    colorSuccess: '#5c6b4a',
    colorWarning: '#86681f',
    colorError: '#8c4136',
    colorTextBase: '#33302b',
    colorText: '#2c2925',
    colorTextSecondary: '#4a453c',
    colorTextTertiary: '#5f5747',
    colorTextDescription: '#5f5747',
    colorBgLayout: '#f7f4ec',
    colorBgContainer: '#fbf9f2',
    colorBorder: '#e3dccb',
    colorBorderSecondary: '#eae3d2',
    borderRadius: 4,
    fontFamily:
      "-apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', sans-serif",
    boxShadowTertiary: '0 1px 2px rgba(51, 48, 43, 0.05), 0 4px 16px rgba(51, 48, 43, 0.06)',
  },
  components: {
    Layout: {
      siderBg: 'transparent',
      headerBg: 'rgba(247, 244, 236, 0.88)',
      headerHeight: 64,
      headerPadding: '0 32px',
    },
    Menu: {
      darkItemBg: 'transparent',
      darkSubMenuItemBg: 'transparent',
      darkItemSelectedBg: 'rgba(178, 141, 79, 0.14)',
      darkItemSelectedColor: '#ecdfc4',
      darkItemColor: 'rgba(240, 233, 216, 0.62)',
      itemHeight: 44,
      itemMarginInline: 12,
      itemBorderRadius: 4,
    },
    Card: {
      borderRadiusLG: 4,
      colorBorderSecondary: '#eae3d2',
      boxShadowTertiary: '0 1px 2px rgba(51, 48, 43, 0.05), 0 8px 24px rgba(51, 48, 43, 0.06)',
    },
    Table: {
      headerBg: '#f3eee1',
      headerColor: '#6b6455',
      headerSplitColor: 'transparent',
      rowHoverBg: '#f3ede0',
      borderColor: '#e4dcc9',
    },
    Tabs: {
      itemSelectedColor: '#8a6540',
      inkBarColor: '#8a6540',
      horizontalItemPadding: '10px 0',
    },
    Button: { borderRadius: 4, controlHeight: 36, fontWeight: 500 },
    Input: { borderRadius: 4 },
    Tag: { borderRadiusSM: 3 },
    Statistic: { titleFontSize: 13, contentFontSize: 28 },
    Modal: { borderRadiusLG: 4 },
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
