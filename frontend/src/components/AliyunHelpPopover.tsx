import { Popover, Typography } from 'antd';
import { QuestionCircleOutlined } from '@ant-design/icons';

const { Text } = Typography;

/** 阿里云专区新功能逻辑讲解：每条一句话讲清“它是怎么工作的”。 */
const ITEMS: { title: string; body: string }[] = [
  {
    title: 'CDT 流量（阿里云监控页）',
    body: '每 5 分钟采样阿里云 CDT 接口，按池汇总——中国内地 20GB/月，非中国内地 200GB/月；本月没流量显示“暂无数据”，不写 0。',
  },
  {
    title: '流量保护',
    body: '每台默认阈值是配额的 90%（国际站 180GB）；超了自动停机，先省钱停机、失败转普通停机；停过就打标记，不再重复停；流量回落自动清标记；手动开机超限会被拦。',
  },
  {
    title: '单机保活',
    body: '每 60 秒巡检，停了就拉起来；可设运行窗口，窗口外停机且不通知；超限时保活让位，绝不拉超限的机器。',
  },
  {
    title: 'DDNS 绑定',
    body: 'DNS 记录可绑实例或换班/均衡组；每 60 秒对账，IP 变了才调 Cloudflare，没变零请求；开机、保活拉起后强制核查一次。',
  },
  {
    title: '联合换班',
    body: '按工时 / 时刻表 / 天数轮流当班；先开新当班、确认跑起来再停旧的，最后同步 DNS；开不起来 3 次且满 180 秒判死，换下一台；全都不行就熔断，等人工重置。',
  },
  {
    title: '流量均衡',
    body: '整点评估，组里只跑一台；哪台当月流量最低就跑哪台，差够 10GB 且当前这台跑满 30 分钟才切换；成员须分属不同账号（流量是账号级的）；超限的机器绝不启动。',
  },
  {
    title: 'Webhook 通知',
    body: '换班、熔断、超限停机、均衡切换这些事，除了 TG 和邮件，还会同时推到配置的 Webhook 地址，带 HMAC 签名，失败只记日志、不重试。',
  },
  {
    title: '实例详情地域修复',
    body: '详情和电源操作现在查实例所在的地域，不再只查租户默认地域，非默认地域的实例也能打开。',
  },
];

function AliyunHelpContent() {
  return (
    <div style={{ maxWidth: 360, fontSize: 13, lineHeight: 1.6 }}>
      {ITEMS.map((it) => (
        <div key={it.title} style={{ marginBottom: 8 }}>
          <div style={{ fontWeight: 600 }}>{it.title}</div>
          <Text type="secondary">{it.body}</Text>
        </div>
      ))}
      <Text type="secondary" style={{ fontSize: 12 }}>
        以上均为 2026-12-04 上线
      </Text>
    </div>
  );
}

/** 侧边栏“阿里云专区”分组标题右侧的“？”：悬停弹出新功能逻辑讲解。 */
export default function AliyunHelpIcon() {
  return (
    <span
      onClick={(e) => e.stopPropagation()}
      onMouseDown={(e) => e.stopPropagation()}
      style={{ display: 'inline-flex', cursor: 'help', opacity: 0.65 }}
    >
      <Popover
        title="阿里云新功能 · 逻辑讲解"
        content={<AliyunHelpContent />}
        placement="right"
        trigger="hover"
        mouseEnterDelay={0.3}
      >
        <QuestionCircleOutlined style={{ fontSize: 13 }} />
      </Popover>
    </span>
  );
}
