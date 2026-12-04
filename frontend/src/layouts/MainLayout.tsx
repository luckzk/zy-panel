import { useMemo, useState } from 'react';
import { Avatar, Breadcrumb, Button, Dropdown, Layout, Menu, Segmented } from 'antd';
import type { MenuProps } from 'antd';
import {
  ApiOutlined,
  BellOutlined,
  BulbOutlined,
  CalendarOutlined,
  CloudServerOutlined,
  ClusterOutlined,
  DashboardOutlined,
  DatabaseOutlined,
  DollarOutlined,
  FolderOpenOutlined,
  GiftOutlined,
  GlobalOutlined,
  HeartOutlined,
  LineChartOutlined,
  LogoutOutlined,
  SafetyOutlined,
  BranchesOutlined,
  SettingOutlined,
  SwapOutlined,
  CodeOutlined,
  ThunderboltOutlined,
  TeamOutlined,
  TableOutlined,
  UserOutlined,
} from '@ant-design/icons';
import { Link, Outlet, useLocation, useNavigate } from 'react-router-dom';
import { useAuthStore } from '../stores/auth';
import { useThemeStore } from '../stores/theme';
import { PageTransition } from '../components/motion';
import AliyunHelpIcon from '../components/AliyunHelpPopover';

const { Header, Sider, Content } = Layout;

/** 侧边栏菜单配置（按云厂商分区） */
interface MenuEntry { key: string; label: string; icon: React.ReactNode }
const MENU_COMMON: MenuEntry[] = [
  { key: '/dashboard', label: '总览', icon: <DashboardOutlined /> },
  { key: '/tenants', label: '租户管理', icon: <UserOutlined /> },
  { key: '/iam', label: 'IAM 用户', icon: <TeamOutlined /> },
  { key: '/instances', label: '实例管理', icon: <CloudServerOutlined /> },
  { key: '/scheduled-tasks', label: '定时任务', icon: <CalendarOutlined /> },
  { key: '/network', label: 'IP 管理', icon: <GlobalOutlined /> },
  { key: '/security', label: '安全组', icon: <SafetyOutlined /> },
  { key: '/volumes', label: '卷管理', icon: <DatabaseOutlined /> },
  { key: '/billing', label: '费用分析', icon: <DollarOutlined /> },
  { key: '/dns', label: 'DNS 解析', icon: <ApiOutlined /> },
  { key: '/notifications', label: '通知渠道', icon: <BellOutlined /> },
  { key: '/terminal', label: 'Web 终端', icon: <CodeOutlined /> },
];
const MENU_OCI: MenuEntry[] = [
  { key: '/snatch-tasks', label: '抢机任务', icon: <ThunderboltOutlined /> },
  { key: '/databases', label: '数据库', icon: <TableOutlined /> },
  { key: '/object-storage', label: '对象存储', icon: <FolderOpenOutlined /> },
  { key: '/monitoring', label: '流量监控', icon: <LineChartOutlined /> },
  { key: '/free-tier', label: '免费额度', icon: <GiftOutlined /> },
];
const MENU_ALIYUN: MenuEntry[] = [
  { key: '/spot-instances', label: '抢占式实例', icon: <ThunderboltOutlined /> },
  { key: '/aliyun-keepalive', label: '单机保活', icon: <HeartOutlined /> },
  { key: '/aliyun-shift-groups', label: '联合换班', icon: <SwapOutlined /> },
  { key: '/aliyun-balance-groups', label: '流量均衡', icon: <BranchesOutlined /> },
  { key: '/aliyun-images', label: '镜像管理', icon: <DatabaseOutlined /> },
  { key: '/aliyun-vpc', label: 'VPC 网络', icon: <ClusterOutlined /> },
  { key: '/aliyun-oss', label: 'OSS 对象存储', icon: <FolderOpenOutlined /> },
  { key: '/aliyun-rds', label: 'RDS 数据库', icon: <TableOutlined /> },
  { key: '/aliyun-monitoring', label: '流量监控', icon: <LineChartOutlined /> },
];
/** 系统区：与云资源无关，独立放底部 */
const MENU_SYSTEM: MenuEntry[] = [
  { key: '/system', label: '系统设置', icon: <SettingOutlined /> },
];
/** 扁平列表（供选中态与面包屑复用） */
const MENU_ITEMS: MenuEntry[] = [...MENU_COMMON, ...MENU_OCI, ...MENU_ALIYUN, ...MENU_SYSTEM];

/** 面包屑文案映射 */
const CRUMB_MAP: Record<string, string> = {
  dashboard: '总览',
  tenants: '租户管理',
  instances: '实例管理',
  'snatch-tasks': '抢机任务',
  'spot-instances': '抢占式实例',
  'aliyun-keepalive': '单机保活',
  'aliyun-shift-groups': '联合换班',
  'aliyun-balance-groups': '流量均衡',
  'aliyun-images': '镜像管理',
  'aliyun-vpc': 'VPC 网络',
  'aliyun-oss': 'OSS 对象存储',
  'aliyun-rds': 'RDS 数据库',
  'aliyun-monitoring': '流量监控',
  'scheduled-tasks': '定时任务',
  network: 'IP 管理',
  security: '安全组',
  volumes: '卷管理',
  'object-storage': '对象存储',
  monitoring: '流量监控',
  billing: '费用分析',
  'free-tier': '免费额度',
  dns: 'DNS 解析',
  notifications: '通知渠道',
  terminal: 'Web 终端',
  iam: 'IAM 用户',
  databases: '数据库',
  system: '系统设置',
};

/** 主布局：侧边栏菜单 + 顶栏面包屑/主题切换/用户信息 + 内容区 */
export default function MainLayout() {
  const [collapsed, setCollapsed] = useState(false);
  const location = useLocation();
  const navigate = useNavigate();
  const { user, logout } = useAuthStore();
  const { mode, setMode, dark } = useThemeStore();

  const selectedKey = useMemo(() => {
    const hit = MENU_ITEMS.find((m) => location.pathname.startsWith(m.key));
    return hit ? [hit.key] : [];
  }, [location.pathname]);

  const crumbs = useMemo(
    () =>
      location.pathname
        .split('/')
        .filter(Boolean)
        .map((p, i, arr) =>
          // /tenants/:id 的数字段显示为“租户详情”，而不是裸 id
          /^\d+$/.test(p) && arr[i - 1] === 'tenants' ? '租户详情' : (CRUMB_MAP[p] ?? p),
        ),
    [location.pathname],
  );

  const toItem = (m: MenuEntry) => ({
    key: m.key,
    icon: m.icon,
    label: <Link to={m.key}>{m.label}</Link>,
  });
  const menuItems: MenuProps['items'] = [
    ...MENU_COMMON.map(toItem),
    { type: 'group' as const, label: 'OCI 专区', children: MENU_OCI.map(toItem) },
    {
      type: 'group' as const,
      // 分组标题右侧的“？”：悬停弹出最近阿里云新功能的逻辑讲解
      label: (
        <span style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', width: '100%' }}>
          <span>阿里云专区</span>
          <AliyunHelpIcon />
        </span>
      ),
      children: MENU_ALIYUN.map(toItem),
    },
    { type: 'group' as const, label: '系统', children: MENU_SYSTEM.map(toItem) },
  ];

  const userMenu: MenuProps = {
    items: [
      {
        key: 'logout',
        icon: <LogoutOutlined />,
        label: '退出登录',
        onClick: () => {
          logout();
          navigate('/login', { replace: true });
        },
      },
    ],
  };

  return (
    <Layout style={{ height: '100vh', overflow: 'hidden' }}>
      <Sider collapsible collapsed={collapsed} onCollapse={setCollapsed} theme={dark ? 'dark' : 'light'}>
        <div
          style={{
            height: 64,
            flexShrink: 0,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            fontWeight: 700,
            fontSize: collapsed ? 18 : 16,
            whiteSpace: 'nowrap',
            overflow: 'hidden',
          }}
        >
          {collapsed ? (
            <img src="/favicon.svg" alt="zy" style={{ width: 28, height: 28 }} />
          ) : (
            <span style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <img src="/favicon.svg" alt="zy-panel" style={{ width: 26, height: 26 }} />
              zy-panel
            </span>
          )}
        </div>
        <div style={{ flex: 1, overflowY: 'auto', minHeight: 0, paddingBottom: 48 }}>
          <Menu mode="inline" selectedKeys={selectedKey} items={menuItems} theme={dark ? 'dark' : 'light'} />
        </div>
      </Sider>
      <Layout style={{ height: '100vh', overflow: 'hidden' }}>
        <Header
          style={{
            padding: '0 24px',
            flexShrink: 0,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            background: mode === 'futuristic' ? undefined : dark ? '#141414' : '#fff',
            borderBottom:
              mode === 'futuristic' ? undefined : dark ? '1px solid #303030' : '1px solid #f0f0f0',
          }}
        >
          <Breadcrumb items={crumbs.map((c) => ({ title: c }))} />
          <div style={{ display: 'flex', alignItems: 'center', gap: 16 }}>
            {/* 主题切换：浅色 / 深色 / 未来主义 */}
            <Segmented
              size="small"
              value={mode}
              onChange={(v) => setMode(v as 'light' | 'dark' | 'futuristic')}
              options={[
                { value: 'light', label: '浅色' },
                { value: 'dark', label: '深色' },
                { value: 'futuristic', label: '未来' },
              ]}
            />
            <Button type="text" icon={<BulbOutlined />} size="small">
              v0.1.0
            </Button>
            <Dropdown menu={userMenu} placement="bottomRight">
              <span style={{ cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 8 }}>
                <Avatar size="small" icon={<UserOutlined />} />
                {user?.username ?? '管理员'}
              </span>
            </Dropdown>
          </div>
        </Header>
        <Content style={{ margin: 24, flex: 1, overflowY: 'auto', minHeight: 0 }}>
          <PageTransition routeKey={location.pathname}>
            <Outlet />
          </PageTransition>
        </Content>
      </Layout>
    </Layout>
  );
}
