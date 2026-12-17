// jsdom 不自带类型声明，官方类型包（@types/jsdom）会为整个 API 表面引入
// 一条新的开发依赖。测试环境只用到"造一个 DOM 拿 localStorage"这一处，
// 所以按实际用到的接口做最小声明，避免为了两个成员装一整个类型包。
declare module 'jsdom' {
  export class JSDOM {
    constructor(html?: string, options?: { url?: string });
    readonly window: Window & typeof globalThis;
  }
}
