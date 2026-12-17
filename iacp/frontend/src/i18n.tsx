/* eslint-disable react-refresh/only-export-components */
import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import { setDomLanguage } from './i18nRuntime';

export type Lang = 'zh' | 'en';

type Dict = Record<string, string>;

/** 目前纳入国际化的范围：导航、登录/注册、用户管理、通用按钮与状态提示。 */
const ZH: Dict = {
  'users.notificationEmail': '通知邮箱',
  'users.notificationSave': '保存邮箱',
  'users.notificationHint': '任务完成后发送邮件；留空表示关闭邮件通知',
  'users.notificationSaved': '通知邮箱已更新',
  'nav.examples': '意图示例',
  'nav.dashboard': '仪表盘',
  'nav.agents': '智能体管理',
  'nav.projects': '项目列表',
  'nav.ide': '项目IDE',
  'nav.intents': '意图提交',
  'nav.intentManage': '意图管理',
  'nav.tasks': '任务编排',
  'nav.executions': '执行监控',
  'nav.knowledge': '知识库',
  'knowledge.emptyEvidence': '证据库暂无文档，执行任务后产物会自动写入',
  'nav.messages': '消息日志',
  'nav.skills': '技能配置',
  'nav.pro': 'Pro 能力',
  'nav.ops': '运维中心',
  'nav.users': '用户管理',
  'nav.health': '健康检查',
  'nav.apiDocs': 'API 文档',
  'header.backendOnline': '后端 在线',
  'header.backendOffline': '后端 离线',
  'header.logout': '退出',
  'header.security': '安全设置',
  'header.language': '切换到英文',
  'header.skip': '跳到主要内容',
  'login.brandSub': '意图驱动的多智能体协同编程平台',
  'login.brandSlogan1': '以自然语言为舵，令众智能体同舟共济。',
  'login.tabLogin': '登录',
  'login.tabRegister': '注册',
  'login.welcome': '欢迎归来',
  'login.createAccount': '创建账户',
  'login.loginHint': '请使用账户登录以继续。',
  'login.registerHint':
    '首个注册用户将成为管理员（如后端配置了引导令牌需一并填写），之后注册的均为普通用户。',
  'login.username': '用户名',
  'login.nickname': '昵称',
  'login.bootstrapToken': '管理员引导令牌',
  'login.bootstrapExtra': '仅当后端配置了 BOOTSTRAP_ADMIN_TOKEN 且你是首个注册用户时需要',
  'login.password': '密码',
  'login.submitLogin': '登 录',
  'login.submitRegister': '创建并登录',
  'login.recoveryToggle': '验证器丢失？使用恢复码',
  'login.otpToggle': '改用密码 + 动态验证码',
  'login.optional': '可选',
  'login.emptyToken': '没有可留空',
  'login.successLogin': '登录成功',
  'login.successRegister': '注册成功',
  'login.failed': '操作失败，请稍后重试',
  'login.usernameRequired': '请输入用户名',
  'login.passwordRequired': '请输入密码',
  'login.usernameTooShort': '至少 3 个字符',
  'login.passwordTooShort': '至少 6 个字符',
  'login.passwordWeak': '至少 8 位，且同时包含字母和数字',
  'login.email': '通知邮箱',
  'login.emailHint': '可选；任务完成后发送通知邮件',
  'login.emailInvalid': '邮箱格式不正确',
  'users.title': '用户管理',
  'users.subtitle': '管理员可查看平台注册用户并启用或禁用普通账户；管理员账户不可被禁用。',
  'users.searchPlaceholder': '按用户名或昵称筛选',
  'users.refresh': '刷新',
  'users.username': '用户名',
  'users.nickname': '昵称',
  'users.role': '角色',
  'users.status': '状态',
  'users.createdAt': '注册时间',
  'users.actions': '操作',
  'users.detail': '详情',
  'users.disable': '禁用',
  'users.enable': '启用',
  'users.active': '正常',
  'users.disabled': '已禁用',
  'users.admin': '管理员',
  'users.user': '普通用户',
  'users.opsAdmin': '运维管理员',
  'users.bizAdmin': '业务管理员',
  'users.disableConfirm': '禁用后该账户的刷新令牌会立即失效，确认禁用？',
  'users.resetPassword': '重置密码',
  'users.resetConfirm': '重置后该用户现有登录令牌会失效，确认继续？',
  'users.resetDone': '临时密码已生成',
  'users.resetTempHint': '临时密码只显示一次，请立即交付用户',
  'users.resetFailed': '重置密码失败',
  'users.updated': '用户状态已更新',
  'users.loadFailed': '用户列表加载失败',
  'users.empty': '暂无用户',
  'users.you': '我',
  'common.ok': '确定',
  'common.cancel': '取消',
  'common.save': '保存',
  'common.delete': '删除',
  'common.refresh': '刷新',
  'common.yes': '是',
  'common.no': '否',
  'common.loadFailed': '加载失败',
  'common.saveFailed': '保存失败',
  'common.deleteFailed': '删除失败',
  'nav.permissions': '权限管理',
  'permissions.pointsTitle': '权限点',
  'permissions.rulesTitle': '路径权限规则',
  'permissions.rulesHint':
    '规则按最长前缀匹配数据库规则；未命中时回退内置规则。变更通过 Redis 广播实时生效。',
  'permissions.addPoint': '新增权限点',
  'permissions.addRule': '新增规则',
  'permissions.key': '权限标识',
  'permissions.keyRequired': '请输入权限标识，如 report:read',
  'permissions.label': '名称',
  'permissions.resource': '资源域',
  'permissions.prefix': '路径前缀',
  'permissions.prefixRequired': '请输入路径前缀，如 /api/v1/reports',
  'permissions.methodScope': '方法范围',
  'permissions.requiredPerm': '所需权限',
  'permissions.permissionHint': '留空表示登录即可访问',
  'permissions.enabled': '启用',
  'permissions.loginOnly': '登录即可',
  'permissions.saved': '已保存，规则变更实时生效',
  'permissions.deleted': '已删除',
  'permissions.deleteConfirm': '确认删除？',
  // ── 接口错误码（后端 detail.code → 可读文案）──────────────
  'err.mfa_required': '需要动态验证码',
  'err.mfa_invalid': '验证码不正确或已过期',
  'err.mfa_not_enabled': '该账号未启用两步验证',
  'err.recovery_code_invalid': '恢复码无效或已使用',
  'err.recovery_codes_exhausted': '恢复码已用尽，请联系管理员重置',
  'err.backup_not_configured': '尚未绑定备用验证器',
  'err.permission_denied': '当前账号无权执行该操作',
  'err.account_locked': '账号已锁定，请稍后再试或联系管理员',
  'err.rate_limited': '操作过于频繁，请稍后再试',
  'err.budget_exceeded': '额度已用尽，本次请求未执行',
  'err.project_not_found': '项目不存在或无权访问',
};

const EN: Dict = {
  'users.notificationEmail': 'Notification email',
  'users.notificationSave': 'Save email',
  'users.notificationHint':
    'Mail is sent when a task finishes; leave empty to turn email notifications off',
  'users.notificationSaved': 'Notification email updated',
  'nav.examples': 'Examples',
  'nav.dashboard': 'Dashboard',
  'nav.agents': 'Agents',
  'nav.projects': 'Projects',
  'nav.ide': 'IDE',
  'nav.intents': 'Submit Intent',
  'nav.intentManage': 'Intent Records',
  'nav.tasks': 'Task Graph',
  'nav.executions': 'Executions',
  'nav.knowledge': 'Knowledge',
  'knowledge.emptyEvidence':
    'No evidence documents yet. Task artifacts will be written here automatically.',
  'nav.messages': 'Message Log',
  'nav.skills': 'Skills',
  'nav.pro': 'Pro Studio',
  'nav.ops': 'Operations',
  'nav.users': 'Users',
  'nav.health': 'Health',
  'nav.apiDocs': 'API Docs',
  'header.backendOnline': 'Backend online',
  'header.backendOffline': 'Backend offline',
  'header.logout': 'Sign out',
  'header.security': 'Security',
  'header.language': 'Switch to Chinese',
  'header.skip': 'Skip to main content',
  'login.brandSub': 'Intent-driven multi-agent collaborative programming platform',
  'login.brandSlogan1': 'Steered by natural language, agents row the same boat.',
  'login.tabLogin': 'Sign in',
  'login.tabRegister': 'Sign up',
  'login.welcome': 'Welcome back',
  'login.createAccount': 'Create account',
  'login.loginHint': 'Sign in with your account to continue.',
  'login.registerHint':
    'The first registered user becomes the administrator (a bootstrap token is required if configured); later sign-ups are regular users.',
  'login.username': 'Username',
  'login.nickname': 'Nickname',
  'login.bootstrapToken': 'Bootstrap token',
  'login.bootstrapExtra':
    'Only required when BOOTSTRAP_ADMIN_TOKEN is configured and you are the first user',
  'login.password': 'Password',
  'login.submitLogin': 'Sign in',
  'login.submitRegister': 'Create and sign in',
  'login.recoveryToggle': 'Lost your authenticator? Use a recovery code',
  'login.otpToggle': 'Use password + authenticator code',
  'login.optional': 'optional',
  'login.emptyToken': 'leave empty if none',
  'login.successLogin': 'Signed in',
  'login.successRegister': 'Account created',
  'login.failed': 'Operation failed, please retry later',
  'login.usernameRequired': 'Please enter a username',
  'login.passwordRequired': 'Please enter a password',
  'login.usernameTooShort': 'At least 3 characters',
  'login.passwordTooShort': 'At least 6 characters',
  'login.passwordWeak': 'At least 8 characters with letters and digits',
  'login.email': 'Notification email',
  'login.emailHint': 'Optional; used to mail you when a task finishes',
  'login.emailInvalid': 'Invalid email address',
  'users.title': 'User management',
  'users.subtitle':
    'Administrators can review registered users and enable or disable regular accounts; admin accounts cannot be disabled.',
  'users.searchPlaceholder': 'Filter by username or nickname',
  'users.refresh': 'Refresh',
  'users.username': 'Username',
  'users.nickname': 'Nickname',
  'users.role': 'Role',
  'users.status': 'Status',
  'users.createdAt': 'Registered at',
  'users.actions': 'Actions',
  'users.detail': 'Details',
  'users.disable': 'Disable',
  'users.enable': 'Enable',
  'users.active': 'Active',
  'users.disabled': 'Disabled',
  'users.admin': 'Admin',
  'users.user': 'User',
  'users.opsAdmin': 'Operations Admin',
  'users.bizAdmin': 'Business Admin',
  'users.disableConfirm': 'Disabling revokes this account refresh tokens immediately. Continue?',
  'users.resetPassword': 'Reset password',
  'users.resetConfirm': 'Reset revokes this user’s current sign-in tokens. Continue?',
  'users.resetDone': 'Temporary password generated',
  'users.resetTempHint': 'The temporary password is shown only once. Deliver it now.',
  'users.resetFailed': 'Failed to reset password',
  'users.updated': 'User status updated',
  'users.loadFailed': 'Failed to load users',
  'users.empty': 'No users yet',
  'users.you': 'you',
  'common.ok': 'OK',
  'common.cancel': 'Cancel',
  'common.save': 'Save',
  'common.delete': 'Delete',
  'common.refresh': 'Refresh',
  'common.yes': 'Yes',
  'common.no': 'No',
  'common.loadFailed': 'Failed to load',
  'common.saveFailed': 'Failed to save',
  'common.deleteFailed': 'Failed to delete',
  'nav.permissions': 'Permissions',
  'permissions.pointsTitle': 'Permission Points',
  'permissions.rulesTitle': 'Path Permission Rules',
  'permissions.rulesHint':
    'Rules match by longest prefix; unmatched paths fall back to built-in rules. Changes take effect immediately via Redis broadcast.',
  'permissions.addPoint': 'Add permission point',
  'permissions.addRule': 'Add rule',
  'permissions.key': 'Permission Key',
  'permissions.keyRequired': 'Required, e.g. report:read',
  'permissions.label': 'Label',
  'permissions.resource': 'Resource',
  'permissions.prefix': 'Path Prefix',
  'permissions.prefixRequired': 'Required, e.g. /api/v1/reports',
  'permissions.methodScope': 'Method Scope',
  'permissions.requiredPerm': 'Required Permission',
  'permissions.permissionHint': 'Leave empty to allow any authenticated user',
  'permissions.enabled': 'Enabled',
  'permissions.loginOnly': 'Login only',
  'permissions.saved': 'Saved; rule changes take effect immediately',
  'permissions.deleted': 'Deleted',
  'permissions.deleteConfirm': 'Delete this entry?',
  // ── API error codes (backend detail.code → readable text) ──
  'err.mfa_required': 'Two-factor code required',
  'err.mfa_invalid': 'Invalid or expired verification code',
  'err.mfa_not_enabled': 'Two-factor authentication is not enabled',
  'err.recovery_code_invalid': 'Invalid or already used recovery code',
  'err.recovery_codes_exhausted':
    'All recovery codes used. Please ask an administrator to reset them.',
  'err.backup_not_configured': 'No backup authenticator bound yet',
  'err.permission_denied': 'Your account is not allowed to perform this action',
  'err.account_locked': 'Account locked. Try again later or contact an administrator',
  'err.rate_limited': 'Too many requests. Please retry shortly',
  'err.budget_exceeded': 'Budget exhausted; this request was not executed',
  'err.project_not_found': 'Project not found or access denied',
};

const DICTS: Record<Lang, Dict> = { zh: ZH, en: EN };
const STORAGE_KEY = 'iacp_lang';

interface I18nValue {
  lang: Lang;
  setLang: (lang: Lang) => void;
  toggle: () => void;
  t: (key: string, fallback?: string) => string;
}

const I18nContext = createContext<I18nValue | null>(null);

export function I18nProvider({ children }: { children: ReactNode }) {
  const [lang, setLangState] = useState<Lang>(() => {
    const stored = localStorage.getItem(STORAGE_KEY);
    return stored === 'en' ? 'en' : 'zh';
  });

  useEffect(() => {
    localStorage.setItem(STORAGE_KEY, lang);
    document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en';
    // 浏览器标签页标题不经过 DOM 翻译层（<title> 在 head 里），单独跟随语言切换
    document.title =
      lang === 'en'
        ? 'IACP - Intent-driven multi-agent coding platform'
        : 'IACP - 意图驱动的多智能体协作平台';
    // 全站界面文案：中文时恢复原文，英文时对渲染结果做一次翻译并持续跟随 DOM 更新
    setDomLanguage(lang);
  }, [lang]);

  const value = useMemo<I18nValue>(
    () => ({
      lang,
      setLang: setLangState,
      toggle: () => setLangState((prev) => (prev === 'zh' ? 'en' : 'zh')),
      t: (key, fallback) => DICTS[lang][key] ?? DICTS.zh[key] ?? fallback ?? key,
    }),
    [lang],
  );

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
}

export function useI18n(): I18nValue {
  const ctx = useContext(I18nContext);
  if (!ctx) throw new Error('useI18n 必须在 I18nProvider 内使用');
  return ctx;
}
