(function (global) {
  const { defineComponent, ref, onMounted } = Vue;

  global.LabPanel = defineComponent({
    template: `
      <div class="panel-page">
        <h2 style="margin-top:0">色样比对实验室</h2>
        <p class="lot-meta">ΔE 须在容差内方可锁定配方；试磨批次不得标可售色号。</p>
        <div class="panel-grid">
          <div class="panel-card">
            <h3>色样比对</h3>
            <div class="field"><label>批次 ID</label><input v-model.number="sw.lot_id" type="number" /></div>
            <div class="field"><label>目标 L/a/b</label>
              <motion-input-triple v-model="sw.target" />
            </div>
            <div class="field"><label>实测 L/a/b</label>
              <motion-input-triple v-model="sw.measured" />
            </div>
            <button class="btn primary" @click="compare">提交比对</button>
            <p v-if="compareResult" class="lot-meta">ΔE {{ compareResult.delta_e?.toFixed(2) }} · {{ compareResult.approved ? '通过' : '未通过' }}</p>
          </div>
          <div class="panel-card">
            <h3>配方锁定</h3>
            <div class="field"><label>批次 ID</label><input v-model.number="lockId" type="number" /></div>
            <button class="btn primary" @click="lock">锁定配方</button>
          </div>
          <div class="panel-card">
            <h3>参照色相库</h3>
            <table class="table-mini">
              <tr v-for="p in palette" :key="p.name">
                <td>{{ p.name }}</td>
                <td>{{ p.l }} / {{ p.a }} / {{ p.b }}</td>
              </tr>
            </table>
          </div>
          <div class="panel-card panel-card-wide">
            <h3>各工票色样卡（每张牌各开一卡）</h3>
            <table class="table-mini">
              <thead>
                <tr><th>批号</th><th>色相</th><th>釜号</th><th>ΔE</th><th>比对结论</th></tr>
              </thead>
              <tbody>
                <tr v-for="s in swatchCards" :key="s.swatch_id">
                  <td>{{ s.lot_code }}</td>
                  <td>{{ s.hue_name }}</td>
                  <td>{{ s.kettle_no || '—' }}</td>
                  <td>{{ s.delta_e == null ? '—' : Number(s.delta_e).toFixed(2) }}</td>
                  <td><span class="tag" :class="s.approved ? 'ok' : 'warn'">{{ s.approved ? '通过' : '未通过' }}</span></td>
                </tr>
              </tbody>
            </table>
            <p v-if="!swatchCards.length" class="empty-hint">还没有色样卡；提交比对后每张工票各开一卡</p>
          </div>
        </div>
        <p v-if="message" class="error-banner" style="margin-top:1rem">{{ message }}</p>
      </div>
    `,
    components: {
      MotionInputTriple: {
        props: ["modelValue"],
        emits: ["update:modelValue"],
        template: `
          <div style="display:flex;gap:6px">
            <input type="number" step="0.1" :value="modelValue.l" @input="patch('l', $event.target.value)" />
            <input type="number" step="0.1" :value="modelValue.a" @input="patch('a', $event.target.value)" />
            <input type="number" step="0.1" :value="modelValue.b" @input="patch('b', $event.target.value)" />
          </div>
        `,
        methods: {
          patch(key, val) {
            const next = Object.assign({}, this.modelValue, { [key]: parseFloat(val) });
            this.$emit("update:modelValue", next);
          },
        },
      },
    },
    setup() {
      const sw = ref({
        lot_id: 2,
        target: { l: 38, a: 32, b: -28 },
        measured: { l: 39, a: 30, b: -26 },
      });
      const lockId = ref(2);
      const palette = ref([]);
      const swatchCards = ref([]);
      const message = ref("");
      const compareResult = ref(null);

      async function loadPalette() {
        const data = await InkApi.palette();
        palette.value = data.references || [];
      }

      async function loadSwatchCards() {
        try {
          const data = await InkApi.labSwatches();
          swatchCards.value = data.swatches || [];
        } catch (e) {
          swatchCards.value = [];
        }
      }

      async function compare() {
        message.value = "";
        try {
          const body = {
            lot_id: sw.value.lot_id,
            target_l: sw.value.target.l,
            target_a: sw.value.target.a,
            target_b: sw.value.target.b,
            measured_l: sw.value.measured.l,
            measured_a: sw.value.measured.a,
            measured_b: sw.value.measured.b,
          };
          compareResult.value = await InkApi.compareSwatch(body);
          await loadSwatchCards();
        } catch (e) {
          message.value = e.message;
        }
      }

      async function lock() {
        try {
          await InkApi.lockFormula(lockId.value);
          message.value = "批次 " + lockId.value + " 配方已锁定";
        } catch (e) {
          message.value = e.message;
        }
      }

      onMounted(() => {
        loadPalette();
        loadSwatchCards();
      });
      return { sw, lockId, palette, swatchCards, compare, lock, message, compareResult };
    },
  });
})(window);