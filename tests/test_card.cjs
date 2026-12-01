const assert = require("node:assert/strict");
const test = require("node:test");

let Card;
global.HTMLElement = class {
  attachShadow() { return { innerHTML: "", querySelector: () => null }; }
};
global.customElements = { define: (_name, cls) => { Card = cls; } };
global.window = {};
require("../custom_components/zhangjiajie_water/www/zhangjiajie-water-card.js");

function makeCard(entity, { rejectRegistry = false } = {}) {
  const registry = [
    { entity_id: "sensor.a_balance", config_entry_id: "A", unique_id: "A_balance" },
    { entity_id: "button.a_refresh_data", config_entry_id: "A", unique_id: "A_refresh_data" },
    { entity_id: "sensor.b_current_usage", config_entry_id: "B", unique_id: "B_current_usage" },
    { entity_id: "button.b_refresh_data", config_entry_id: "B", unique_id: "B_refresh_data" },
  ].map((r) => ({ ...r, platform: "zhangjiajie_water" }));
  const card = new Card();
  card.setConfig({ entity });
  card.hass = {
    states: {
      "sensor.a_balance": { state: "999.00" },
      "button.a_refresh_data": { state: "unknown" },
      "sensor.b_current_usage": { state: "12.0" },
      "button.b_refresh_data": { state: "unknown" },
    },
    connection: { sendMessagePromise: async () => {
      if (rejectRegistry) throw new Error("Registry offline");
      return registry;
    } },
  };
  return card;
}

test("a pinned account uses its own readings and refresh action without a balance entity", async () => {
  const card = makeCard("sensor.b_current_usage");
  await card._mapPromise;
  assert.equal(card._entityMap.balance, undefined);
  assert.equal(card._entityMap.refresh_data, "button.b_refresh_data");
  assert.match(card._shadow.innerHTML, /12\.0/);
  assert.doesNotMatch(card._shadow.innerHTML, /999\.00/);
});

test("an unresolved pinned account never picks another account", async () => {
  for (const card of [makeCard("sensor.missing"), makeCard("sensor.b_current_usage", { rejectRegistry: true })]) {
    await card._mapPromise;
    assert.deepEqual(card._entityMap, {});
  }
});

test("a stale registry response cannot rebind a reconfigured card", async () => {
  const card = new Card();
  const pending = [];
  const hass = { states: {}, connection: {
    sendMessagePromise: () => new Promise((resolve) => pending.push(resolve)),
  } };
  const regs = ["a", "b"].map((id) => ({
    platform: "zhangjiajie_water", config_entry_id: id,
    unique_id: `${id}_balance`, entity_id: `sensor.${id}_balance`,
  }));
  card.setConfig({ entity: "sensor.a_balance" });
  card.hass = hass;
  const first = card._mapPromise;
  card.setConfig({ entity: "sensor.b_balance" });
  card.hass = hass;
  pending[1](regs);
  await card._mapPromise;
  pending[0](regs);
  await first;
  assert.equal(card._entityMap.balance, "sensor.b_balance");
});

test("an unconfigured legacy card can still find the default account", async () => {
  const card = makeCard(undefined, { rejectRegistry: true });
  await card._mapPromise;
  assert.equal(card._entityMap.balance, "sensor.a_balance");
  assert.equal(card._entityMap.refresh_data, "button.a_refresh_data");
});
