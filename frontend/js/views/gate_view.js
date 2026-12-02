export const gateView = `
<section class="view gate" v-if="tab===1">
  <header class="view-head"><h2>申报闸</h2><p class="muted">额定与申报上限同屏对照；未同步禁放行</p></header>
  <table class="data-table">
    <thead><tr><th>交易日</th><th>时段</th><th>闸况</th><th>上限核对</th><th>未同步机组</th></tr></thead>
    <tbody>
      <tr v-for="g in gateRows" :key="g.period_id" :class="{ blocked: g.cap_blocked }">
        <td>{{ g.trade_date }}</td><td>{{ g.period_code }}</td>
        <td><span :class="g.state==='closed' ? 'pill locked' : 'pill open'">{{ g.state==='closed' ? '已关闸' : '开放' }}</span></td>
        <td><span :class="g.cap_aligned ? 'pill ok' : 'pill danger'">{{ g.cap_aligned ? '已对齐' : '未对齐·禁放行' }}</span></td>
        <td>
          <span v-if="!g.cap_blockers.length" class="muted">—</span>
          <code v-for="b in g.cap_blockers" :key="b.unit_code" class="block-code">
            {{ b.unit_code }} 额定{{ b.rated_mw }} / 上限{{ b.declared_cap_mw }}
          </code>
        </td>
      </tr>
    </tbody>
  </table>

  <h3 class="section-title">申报上限台账（额定 / 正式上限 / 影子上限）</h3>
  <table class="data-table">
    <thead><tr><th>机组</th><th>额定 MW</th><th>正式申报上限</th><th>生效上限</th><th>影子上限</th><th>同步状态</th></tr></thead>
    <tbody>
      <tr v-for="c in capRows" :key="c.unit_code">
        <td><code>{{ c.unit_code }}</code></td>
        <td class="num">{{ c.rated_mw }}</td>
        <td class="num">{{ c.declared_cap_mw }}</td>
        <td class="num">{{ c.effective_cap_mw }}</td>
        <td class="num">{{ c.pending_cap_mw === null ? '—' : c.pending_cap_mw }}</td>
        <td><span :class="c.cap_synced ? 'pill ok' : 'pill danger'">{{ c.cap_status }}</span></td>
      </tr>
    </tbody>
  </table>
  <p class="hint">额定出力变更须与申报上限同一提交；未升正前沿用旧上限，闸口不得放行。</p>
</section>`;
