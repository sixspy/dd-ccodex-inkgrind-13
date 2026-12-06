(function (global) {
  const { defineComponent, ref, onMounted } = Vue;

  global.KettlePanel = defineComponent({
    template: `
      <div class="panel-page">
        <h2 style="margin-top:0">分散釜与投料</h2>
        <p class="lot-meta">未对中禁止记湿重；双路投料须分通道登记；溶剂阀断禁开研磨计时。
          inkgrind-13 抢釜口径：<b>一釜一张正式牌</b>；甲=落败事务回滚（409 不留牌），乙=落败只留影子排队条（202，不冒充已占）。</p>
        <div class="panel-grid">
          <div class="panel-card" v-for="k in kettles" :key="k.kettle_no">
            <h3>{{ k.label }}（{{ k.kettle_no }}）</h3>
            <div class="tag-row">
              <span class="tag" :class="k.aligned ? 'ok' : 'warn'">对中 {{ k.aligned ? '是' : '否' }}</span>
              <span class="tag" :class="k.solvent_valve_ok ? 'ok' : 'warn'">溶剂阀</span>
              <span class="tag" :class="k.wash_complete ? 'ok' : 'warn'">清洗</span>
              <span class="tag" :class="k.occupied_lot_id ? 'ok' : ''">占用批次 {{ k.occupied_lot_id || '空闲' }}</span>
            </div>

            <div class="claim-tray">
              <h4>牌匣 · {{ k.label }}（{{ k.kettle_no }}）</h4>
              <p v-if="!cardsOf(k.kettle_no).length" class="empty-hint">牌匣为空，尚无工票发牌</p>
              <div v-for="c in cardsOf(k.kettle_no)" :key="c.id"
                   class="claim-card" :class="'claim-' + c.state">
                <div class="claim-card-head">
                  <span class="claim-no">{{ c.card_no }}</span>
                  <span class="tag" :class="stateClass(c.state)">{{ stateLabel(c.state) }}</span>
                </div>
                <div class="lot-meta">工票 {{ c.lot_code || ('批次#' + c.lot_id) }}<span v-if="c.hue_name"> · {{ c.hue_name }}</span></div>
                <div class="lot-meta">口径 {{ c.policy === 'jia' ? '甲·事务回滚' : '乙·影子排队' }} · 持牌人 {{ c.claimed_by_name || c.claimed_by || '—' }}</div>
                <div class="lot-meta" v-if="c.state === 'shadow'">排队位置 #{{ c.queue_pos }}（等待正式牌释放后原子升正）</div>
                <div class="lot-meta" v-if="c.state === 'released'">已于 {{ c.released_at || c.promoted_at }} 释放</div>
                <button v-if="c.state === 'effective'" class="btn" style="margin-top:6px"
                        @click="releaseCard(k.kettle_no, c.lot_id)">释放正式牌 / 队首升正</button>
              </div>
            </div>

            <div class="claim-form">
              <h4>抢釜发牌（两张工票可并发同抢）</h4>
              <div class="field">
                <label>工票批次 ID</label>
                <input v-model.number="claim.lot_id" type="number" />
              </div>
              <div class="field">
                <label>发牌口径（两套不得混用）</label>
                <select v-model="claim.policy">
                  <option value="yi">乙写法：落败留影子排队条（202）</option>
                  <option value="jia">甲写法：落败事务回滚（409）</option>
                </select>
              </div>
              <button class="btn primary" @click="submitClaim(k.kettle_no)">抢釜挂牌</button>
            </div>

            <details class="feed-details">
              <summary>投料湿重登记（老发牌口，同样走甲口径原子事务）</summary>
              <div class="field">
                <label>批次 ID</label>
                <input v-model.number="feed.lot_id" type="number" />
              </div>
              <div class="field">
                <label>通道</label>
                <select v-model="feed.channel">
                  <option value="A">A 路</option>
                  <option value="B">B 路</option>
                </select>
              </div>
              <div class="field">
                <label>湿重 g</label>
                <input v-model.number="feed.wet_weight_g" type="number" step="0.1" />
              </div>
              <div class="field">
                <label>溶剂减重 g</label>
                <input v-model.number="feed.solvent_reduction_g" type="number" step="0.1" />
              </div>
              <button class="btn primary" @click="submitFeed(k.kettle_no)">登记投料</button>
            </details>
            <button class="btn" style="margin-top:8px" @click="completeWash(k.kettle_no)">标记清洗完成</button>
          </div>
        </div>
        <p v-if="message" class="error-banner" :class="{ 'ok-banner': messageOk }" style="margin-top:1rem">{{ message }}</p>
      </div>
    `,
    setup() {
      const kettles = ref([]);
      const trays = ref({});
      const message = ref("");
      const messageOk = ref(false);
      const feed = ref({
        lot_id: 1,
        channel: "A",
        wet_weight_g: 120,
        solvent_reduction_g: 8,
        same_pen_aligned: true,
      });
      const claim = ref({ lot_id: 2, policy: "yi" });

      function cardsOf(kettleNo) {
        const tray = trays.value[kettleNo];
        return (tray && tray.cards) || [];
      }

      function stateLabel(state) {
        return { effective: "已生效正式牌", shadow: "影子排队条", released: "已释放" }[state] || state;
      }

      function stateClass(state) {
        return { effective: "ok", shadow: "warn", released: "" }[state] || "";
      }

      async function load() {
        const data = await InkApi.kettles();
        kettles.value = data.kettles || [];
        const entries = await Promise.all(
          kettles.value.map(async (k) => {
            try {
              const tray = await InkApi.kettleClaims(k.kettle_no);
              return [k.kettle_no, tray];
            } catch (e) {
              return [k.kettle_no, { cards: [] }];
            }
          })
        );
        trays.value = Object.fromEntries(entries);
      }

      function showMessage(text, ok) {
        message.value = text;
        messageOk.value = !!ok;
      }

      async function submitFeed(kettleNo) {
        message.value = "";
        try {
          const res = await InkApi.feed(kettleNo, feed.value);
          showMessage("釜 " + kettleNo + " 投料已登记（发牌结果：" + (res.claim_outcome || "recorded") + "）", true);
          await load();
        } catch (e) {
          showMessage(e.message, false);
        }
      }

      async function submitClaim(kettleNo) {
        message.value = "";
        try {
          const res = await InkApi.claimKettle(kettleNo, {
            lot_id: claim.value.lot_id,
            policy: claim.value.policy,
          });
          if (res.outcome === "queued_shadow") {
            showMessage(
              "釜 " + kettleNo + "：工票 " + res.card.lot_code +
              " 未取得正式牌，已留影子排队条（#" + res.queue_position + "），不占釜",
              true
            );
          } else if (res.outcome === "already_effective") {
            showMessage("釜 " + kettleNo + "：该工票已持唯一正式牌 " + res.card.card_no, true);
          } else {
            showMessage(
              "釜 " + kettleNo + "：工票 " + res.card.lot_code +
              " 原子取得唯一正式牌 " + res.card.card_no + "，占用灯已亮",
              true
            );
          }
          await load();
        } catch (e) {
          showMessage(e.message, false);
          await load();
        }
      }

      async function releaseCard(kettleNo, lotId) {
        message.value = "";
        try {
          const res = await InkApi.releaseKettleClaim(kettleNo, lotId);
          if (res.outcome === "promoted") {
            showMessage("釜 " + kettleNo + "：旧牌已释放，影子队首 " + res.card.lot_code + " 已原子升正为 " + res.card.card_no, true);
          } else {
            showMessage("釜 " + kettleNo + "：正式牌已释放，无排队工票，占用格熄灭", true);
          }
          await load();
        } catch (e) {
          showMessage(e.message, false);
        }
      }

      async function completeWash(kettleNo) {
        try {
          await InkApi.washComplete(kettleNo);
          showMessage("釜 " + kettleNo + " 清洗完成，清洗闸放行挂牌", true);
          await load();
        } catch (e) {
          showMessage(e.message, false);
        }
      }

      onMounted(load);
      return {
        kettles, trays, feed, claim, message, messageOk,
        cardsOf, stateLabel, stateClass,
        submitFeed, submitClaim, releaseCard, completeWash,
      };
    },
  });
})(window);
