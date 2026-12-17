import { Component, type ErrorInfo, type ReactNode } from 'react';
import { Button, Result, Space, Typography } from 'antd';

import { isChunkLoadError } from './chunkError';

/**
 * 路由级错误边界。
 *
 * React 18 里任何未被捕获的渲染异常都会让整棵组件树卸载——用户看到的是
 * 纯白页面，连"刷新"按钮都没有。20 多个页面里只要有一处读到 undefined
 * （接口返回结构变了、权限字段缺失），整个控制台就废了，还看不出原因。
 *
 * 另一类更常见的白屏来自懒加载分包：发版后旧 tab 里保留的还是上一版
 * index.html，导航到 /tasks 时请求的 `Tasks-<旧hash>.js` 已经 404，
 * 动态 import 直接 reject。Suspense 只处理 pending，不处理 reject，
 * 结果同样是白屏。这里把两者都兜住，并针对分包失败给出"重新加载"。
 */

interface Props {
  children: ReactNode;
}

interface State {
  error: Error | null;
}

export default class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    // 保留堆栈便于定位；浏览器控制台是这类前端异常的唯一现场
    console.error('[ErrorBoundary] 页面渲染失败', error, info.componentStack);
  }

  private reload = () => {
    window.location.reload();
  };

  private goHome = () => {
    // 整页跳转而非 navigate：错误边界已让当前树处于异常态，
    // 走路由会让同一个组件继续挂着错误状态
    window.location.href = '/dashboard';
  };

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;

    if (isChunkLoadError(error)) {
      return (
        <Result
          status="warning"
          title="页面资源已更新"
          subTitle="系统发布过新版本，当前页面引用的脚本已失效。重新加载即可恢复。"
          extra={
            <Button type="primary" onClick={this.reload}>
              重新加载页面
            </Button>
          }
        />
      );
    }

    return (
      <Result
        status="error"
        title="页面出错了"
        subTitle="这个页面在渲染时遇到异常，其他功能不受影响。可以先刷新重试；如果反复出现，请把下面的错误信息反馈给管理员。"
        extra={
          <Space>
            <Button type="primary" onClick={this.reload}>
              刷新页面
            </Button>
            <Button onClick={this.goHome}>返回首页</Button>
          </Space>
        }
      >
        <Typography.Paragraph
          data-i18n-ignore
          type="secondary"
          style={{ fontSize: 12, whiteSpace: 'pre-wrap', wordBreak: 'break-all' }}
        >
          {error.message || String(error)}
        </Typography.Paragraph>
      </Result>
    );
  }
}
