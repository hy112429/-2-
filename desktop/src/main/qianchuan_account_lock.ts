let activeAdvertiser: number | null = null

/** 千川各广告主共用一个 Chrome，所有会改变当前页面的动作串行执行。 */
export function reserveQianchuanAccount(id: number): boolean {
  if (activeAdvertiser !== null) return false
  activeAdvertiser = id
  return true
}

export function releaseQianchuanAccount(id: number): void {
  if (activeAdvertiser === id) activeAdvertiser = null
}
