/**
 * 懒加载分包失效判定。
 *
 * 单独成文件而不是挂在 ErrorBoundary 里：那个文件只应导出组件，
 * 混着导出工具函数会破坏 fast refresh（改一行工具函数就要整页重载）。
 */

/** 判断是否为懒加载分包拉取失败（发版后旧 chunk 失效）。 */
export function isChunkLoadError(error: unknown): boolean {
  if (!error) return false;
  const err = error as { name?: string; message?: string };
  if (err.name === 'ChunkLoadError') return true;
  const message = String(err.message || '');
  return /dynamically imported module|Importing a module script failed|Loading chunk/i.test(
    message,
  );
}
