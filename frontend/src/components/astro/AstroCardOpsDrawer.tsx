import { ReloadOutlined } from "@ant-design/icons";
import { Alert, Button, Drawer, Select, Space, Table, Tag, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useEffect, useState } from "react";

import {
  AstroCardApiError,
  fetchWebAstroOps,
  reconcileWebAstroOp,
  type WebAstroCard,
  type WebAstroCardOpRecord,
} from "../../api/astroCards";

interface AstroCardOpsDrawerProps {
  open: boolean;
  onClose: () => void;
  onCardSynced?: (card: WebAstroCard) => void;
  onCardDeleted?: (cardId: string) => void;
}

export function AstroCardOpsDrawer({ open, onClose, onCardSynced, onCardDeleted }: AstroCardOpsDrawerProps) {
  const [ops, setOps] = useState<WebAstroCardOpRecord[]>([]);
  const [loading, setLoading] = useState(false);
  const [statusFilter, setStatusFilter] = useState<string | undefined>(undefined);
  const [reconcilingId, setReconcilingId] = useState<string | null>(null);
  const [banner, setBanner] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const load = async (status?: string) => {
    setLoading(true);
    setErrorMsg(null);
    try {
      const res = await fetchWebAstroOps({ limit: 80, status });
      setOps(res.ops);
    } catch (err: unknown) {
      setErrorMsg(err instanceof Error ? err.message : "加载审计日志失败");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (open) {
      setBanner(null);
      void load(statusFilter);
    }
  }, [open, statusFilter]);

  const handleReconcile = async (opId: string) => {
    setReconcilingId(opId);
    setErrorMsg(null);
    try {
      const res = await reconcileWebAstroOp(opId);
      setBanner(`对账完成（${res.status}）：${res.message}`);
      if (res.deleted) {
        onCardDeleted?.(res.card_id);
      } else if (res.card) {
        onCardSynced?.(res.card);
      }
      await load(statusFilter);
    } catch (err: unknown) {
      if (err instanceof AstroCardApiError && err.code === "RECONCILE_INCONCLUSIVE") {
        setErrorMsg("远端返回异常空列表，暂无法确认删卡结果（op 保持未决），请稍后重试对账");
      } else {
        setErrorMsg(err instanceof Error ? err.message : "只读对账失败");
      }
    } finally {
      setReconcilingId(null);
    }
  };

  const columns: ColumnsType<WebAstroCardOpRecord> = [
    {
      title: "时间",
      dataIndex: "created_at_ms",
      width: 145,
      render: (ms: number) => new Date(ms).toLocaleString(),
    },
    {
      title: "卡片 / 类型",
      key: "card",
      width: 165,
      render: (_, r) => (
        <Space direction="vertical" size={2}>
          <Space size={4} wrap>
            <strong>{r.card_name || r.card_id || "全局开关"}</strong>
            {r.kind === "delete" ? (
              <Tag color="red" style={{ margin: 0, fontSize: 11 }}>
                删卡
              </Tag>
            ) : null}
          </Space>
          <Typography.Text type="secondary" style={{ fontSize: 11 }}>
            {r.kind} · {r.source} · {r.browser_label || "web"}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: "级别 / 状态",
      key: "st",
      width: 120,
      render: (_, r) => (
        <Space direction="vertical" size={2}>
          <Tag>{r.risk_level}</Tag>
          <Tag
            color={
              r.status === "confirmed" || r.status === "confirmed_by_recheck"
                ? "green"
                : r.status === "unknown" || r.status === "submitting"
                  ? "red"
                  : r.status === "diverged"
                    ? "volcano"
                    : "default"
            }
          >
            {r.status}
          </Tag>
        </Space>
      ),
    },
    {
      title: "差异与结果",
      key: "diff",
      render: (_, r) => (
        <Space direction="vertical" size={2}>
          {r.diff.map((d, i) => (
            <span key={i} style={{ fontSize: 12 }}>
              {String(d.label ?? d.field ?? "")}: {String(d.before ?? "")} → {String(d.after ?? "")}
            </span>
          ))}
          {r.message ? (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {r.message}
            </Typography.Text>
          ) : null}
        </Space>
      ),
    },
    {
      title: "操作",
      key: "op",
      width: 96,
      render: (_, r) =>
        r.status === "unknown" || r.status === "submitting" ? (
          <Button
            size="small"
            danger
            loading={reconcilingId === r.id}
            onClick={() => void handleReconcile(r.id)}
          >
            同步对账
          </Button>
        ) : null,
    },
  ];

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={780}
      title="Astro 卡片变更审计与对账账本"
      extra={
        <Space>
          <Select
            size="small"
            allowClear
            placeholder="全部状态"
            style={{ width: 140 }}
            value={statusFilter}
            onChange={(v) => setStatusFilter(v)}
            options={[
              { value: "unknown", label: "仅未决 (unknown)" },
              { value: "confirmed", label: "已生效 (confirmed)" },
              { value: "confirmed_by_recheck", label: "回查确认" },
              { value: "not_applied", label: "未生效 (not_applied)" },
              { value: "diverged", label: "分歧 (diverged)" },
              { value: "failed", label: "失败 (failed)" },
            ]}
          />
          <Button size="small" icon={<ReloadOutlined />} loading={loading} onClick={() => void load(statusFilter)}>
            刷新
          </Button>
        </Space>
      }
    >
      <Space direction="vertical" size={12} style={{ width: "100%" }}>
        {banner ? <Alert type="info" showIcon message={banner} /> : null}
        {errorMsg ? <Alert type="error" showIcon message={errorMsg} /> : null}
        <Table
          size="small"
          loading={loading}
          pagination={{ pageSize: 20, showSizeChanger: false }}
          rowKey={(r) => r.id}
          columns={columns}
          dataSource={ops}
        />
      </Space>
    </Drawer>
  );
}
