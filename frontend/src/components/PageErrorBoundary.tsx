import { Button, Result, Space, Spin, Typography } from "antd";
import { Component, type ErrorInfo, type ReactNode } from "react";

import {
  forceManualReload,
  isChunkLoadError,
  tryReloadOnceForChunkError,
} from "../utils/chunkRecovery";

interface PageErrorBoundaryProps {
  children: ReactNode;
  resetKey?: string;
  scope?: "page" | "root";
  reloadFn?: () => void;
}

interface PageErrorBoundaryState {
  hasError: boolean;
  isChunkError: boolean;
  autoReloading: boolean;
}

const INITIAL_STATE: PageErrorBoundaryState = {
  hasError: false,
  isChunkError: false,
  autoReloading: false,
};

export class PageErrorBoundary extends Component<PageErrorBoundaryProps, PageErrorBoundaryState> {
  state: PageErrorBoundaryState = INITIAL_STATE;

  static getDerivedStateFromError(error: unknown): PageErrorBoundaryState {
    return {
      hasError: true,
      isChunkError: isChunkLoadError(error),
      autoReloading: false,
    };
  }

  componentDidCatch(error: unknown, _info: ErrorInfo): void {
    if (isChunkLoadError(error) && tryReloadOnceForChunkError(this.props.reloadFn)) {
      this.setState({ autoReloading: true });
    }
  }

  componentDidUpdate(prevProps: PageErrorBoundaryProps): void {
    if (this.state.hasError && prevProps.resetKey !== this.props.resetKey) {
      this.setState(INITIAL_STATE);
    }
  }

  render(): ReactNode {
    if (!this.state.hasError) {
      return this.props.children;
    }

    if (this.state.autoReloading) {
      return (
        <div className="page-loading" role="status" aria-live="polite">
          <Space direction="vertical" align="center" size={12}>
            <Spin />
            <Typography.Text type="secondary">检测到新版本，正在自动刷新页面…</Typography.Text>
          </Space>
        </div>
      );
    }

    const { scope = "page", reloadFn } = this.props;
    const { isChunkError } = this.state;

    return (
      <div className="page-loading">
        <Result
          status={isChunkError ? "warning" : "error"}
          title={isChunkError ? "页面资源已更新或加载失败" : "当前页面加载异常"}
          subTitle={
            isChunkError
              ? "服务端可能刚发布新版本，请点击下方按钮重新加载最新页面。"
              : "请刷新页面，或切换左侧其他功能页重试。"
          }
          extra={(
            <Space>
              <Button type="primary" onClick={() => forceManualReload(reloadFn)}>
                立即刷新页面
              </Button>
              {scope === "page" && !isChunkError && (
                <Button onClick={() => this.setState(INITIAL_STATE)}>
                  重试当前页
                </Button>
              )}
            </Space>
          )}
        />
      </div>
    );
  }
}
