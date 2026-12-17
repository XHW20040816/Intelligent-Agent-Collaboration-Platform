/** 任务进度 WebSocket：认证凭据由同源握手携带的 HttpOnly Cookie 提供。 */
export function createStatusWebSocket(): WebSocket {
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const wsUrl = `${protocol}//${window.location.host}/api/v1/ws`;
  // 认证凭据由同源握手自动携带的 HttpOnly Cookie 提供（后端 _ws_token 读取）
  return new WebSocket(wsUrl);
}
