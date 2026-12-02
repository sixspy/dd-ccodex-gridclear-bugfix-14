export const unitsView = `
<section class="view units" v-if="tab===7">
  <header class="view-head"><h2>发电机组</h2><p class="muted">额定与申报上限同屏；额定变更须同步上限</p></header>
  <div class="unit-cards">
    <article v-for="u in units" :key="u.id" class="unit-card" :data-fuel="u.fuel_type" :class="{ misaligned: !u.cap_synced }">
      <h3>{{ u.unit_name }} <code>{{ u.unit_code }}</code></h3>
      <dl>
        <motion-card label="燃料" :value="u.fuel_type"/>
        <motion-card label="额定MW" :value="u.rated_mw"/>
        <motion-card label="申报上限MW" :value="u.declared_cap_mw"/>
        <motion-card label="最小MW" :value="u.min_output_mw"/>
        <motion-card label="节点" :value="u.grid_node"/>
        <motion-card label="所属" :value="u.owner_name || u.owner_key"/>
      </dl>
      <p :class="u.cap_synced ? 'cap-note ok' : 'cap-note danger'">
        {{ u.cap_synced ? '额定与上限已对齐' : '额定 ' + u.rated_mw + ' / 上限 ' + u.declared_cap_mw + ' 未对齐，禁放行' }}
      </p>
      <div class="cap-actions" v-if="canTrade">
        <input v-model.number="ratedDraft[u.unit_code]" type="number" step="1" :placeholder="u.rated_mw"/>
        <button class="btn sm" @click="doChangeRated(u.unit_code)">改额定（入影子上限）</button>
        <button class="btn sm accent" v-if="canDispatch && u.pending_cap_mw !== null" @click="doSyncCap(u.unit_code)">上限升正</button>
      </div>
    </article>
  </div>
</section>`;
