const test = require("node:test");
const assert = require("node:assert/strict");

require("../frontend/chat-state.js");

test("streams assistant deltas and reconciles the durable message", () => {
  let state = ChatState.initialState();
  state = ChatState.applyEvent(state, "run-1", {
    kind: "messages",
    payload: { message_id: "assistant:run-1", delta: "你" },
  });
  state = ChatState.applyEvent(state, "run-1", {
    kind: "messages",
    payload: { message_id: "assistant:run-1", delta: "好" },
  });
  assert.equal(state.messages["assistant:run-1"].content, "你好");
  state = ChatState.applyEvent(state, "run-1", {
    kind: "custom",
    sequence: 4,
    payload: {
      kind: "chat.message.completed",
      message_id: "message-1",
      content: "你好",
      sequence: 2,
      created_at: "2026-07-23T10:00:01Z",
    },
  });
  assert.equal(state.messages["assistant:run-1"], undefined);
  assert.equal(state.messages["message-1"].content, "你好");
  assert.equal(state.messages["message-1"].created_at, "2026-07-23T10:00:01Z");
});

test("restores itinerary artifacts on the durable assistant message", () => {
  let state = ChatState.initialState();
  const artifacts = [{
    type: "itinerary_collection", title: "南京方案", match_kind: "exact",
    items: [{ itinerary_id: "itinerary-1", destination: "南京", duration_days: 3 }],
  }];
  state = ChatState.applyEvent(state, "run-cards", {
    kind: "custom", sequence: 2,
    payload: {
      kind: "chat.message.completed", message_id: "message-cards",
      content: "找到了。", artifacts, sequence: 4,
    },
  });
  assert.deepEqual(state.messages["message-cards"].artifacts, artifacts);
  const reloaded = ChatState.upsertMessage(ChatState.initialState(), {
    id: "message-cards", role: "assistant", content: "找到了。", artifacts,
  });
  assert.equal(reloaded.messages["message-cards"].artifacts[0].items[0].itinerary_id, "itinerary-1");
});

test("aggregates productized agent activity by tool call", () => {
  let state = ChatState.initialState();
  state.runs.chat = { id: "chat", kind: "chat", status: "running" };
  for (const [sequence, suffix] of [[1, "started"], [0, "progress"], [2, "completed"]]) {
    state = ChatState.applyEvent(state, "chat", {
      kind: "custom", sequence,
      payload: {
        kind: `agent.activity.${suffix}`, activity_id: "tool:one",
        activity_type: "itinerary_search", label: "正在查找保存的旅行方案",
      },
    });
  }
  assert.equal(Object.keys(state.agentActivities).length, 1);
  assert.equal(state.agentActivities["tool:one"].status, "completed");
  assert.equal(state.runs.chat.agent_activity.activity_type, "itinerary_search");
});

test("does not resurrect a legacy planning card beside a chat reply", () => {
  let state = ChatState.initialState();
  state = ChatState.applyEvent(state, "chat-run", {
    kind: "custom",
    sequence: 1,
    payload: {
      kind: "chat.message.completed",
      message_id: "assistant-before-plan",
      content: "请补充日期",
      sequence: 2,
      created_at: "2026-07-23T10:00:01Z",
    },
  });
  state.runs["formal-plan"] = {
    id: "formal-plan", kind: "travel_plan", status: "queued",
    created_at: "2026-07-23T10:00:02Z",
  };
  assert.deepEqual(
    ChatState.activityItems(state).map(item => item.key),
    ["message:assistant-before-plan"],
  );
});

test("keeps independent run cards and ignores duplicate cursors", () => {
  let state = ChatState.initialState();
  state.runs = {
    "run-a": { id: "run-a", status: "running" },
    "run-b": { id: "run-b", status: "queued" },
  };
  state = ChatState.applyEvent(state, "run-a", {
    kind: "custom",
    sequence: 3,
    payload: { kind: "run.status", status: "succeeded" },
  });
  const duplicated = ChatState.applyEvent(state, "run-a", {
    kind: "custom",
    sequence: 3,
    payload: { kind: "run.status", status: "failed" },
  });
  assert.equal(duplicated.runs["run-a"].status, "succeeded");
  assert.equal(duplicated.runs["run-b"].status, "queued");
});

test("makes a completed itinerary actionable without requiring a reload", () => {
  let state = ChatState.initialState();
  state.runs.revision = {
    id: "revision",
    kind: "revision",
    status: "running",
    request_snapshot: {},
  };
  state = ChatState.applyEvent(state, "revision", {
    kind: "custom",
    sequence: 6,
    payload: {
      kind: "planning.itinerary_created",
      itinerary_id: "itinerary-v2",
      destination: "泉州",
    },
  });
  state = ChatState.applyEvent(state, "revision", {
    kind: "custom",
    sequence: 7,
    payload: { kind: "run.status", status: "succeeded" },
  });
  assert.equal(state.runs.revision.status, "succeeded");
  assert.equal(state.runs.revision.result_itinerary_id, "itinerary-v2");
  assert.equal(state.runs.revision.request_snapshot.destination, "泉州");
});

test("stores planning briefs by id", () => {
  let state = ChatState.initialState();
  state = ChatState.applyEvent(state, "chat-run", {
    kind: "custom",
    sequence: 1,
    payload: {
      kind: "planning_brief.ready",
      brief_id: "brief-a",
      status: "ready",
      summary: { destination: "云南", days: 5 },
      missing_fields: [],
    },
  });
  assert.equal(state.briefs["brief-a"].data.destination, "云南");
  assert.equal(state.briefs["brief-a"].status, "ready");
});

test("keeps explicit constraints but drops silent memory projections from brief events", () => {
  let state = ChatState.initialState();
  state = ChatState.applyEvent(state, "chat-run", {
    kind: "custom", sequence: 2,
    payload: {
      kind: "planning_brief.ready", brief_id: "brief-memory", status: "ready",
      summary: {
        destination: "东京", trip_budget: "5000 元",
        trip_constraints: [{ id: "c1", category: "travel_pace", value_text: "每天最多三个景点", polarity: "require" }],
      },
      missing_fields: [],
      memory_context: {
        revision: 4, status: "succeeded",
        applied_facts: [{ fact_id: "f1", category: "dietary_requirement", value_text: "避开花生" }],
        excluded_facts: [],
      },
      effective_constraints: [{ id: "c1", value_text: "每天最多三个景点" }],
      constraint_coverage: [{ constraint_id: "c1", status: "applied" }],
    },
  });
  const brief = state.briefs["brief-memory"];
  assert.equal(brief.memory_context, undefined);
  assert.equal(brief.effective_constraints, undefined);
  assert.equal(brief.constraint_coverage, undefined);
  assert.deepEqual(ChatState.briefViewModel(brief).preferences, [
    ["本次预算", "5000 元"], ["旅行节奏 · 必须", "每天最多三个景点"],
  ]);
  assert.equal(ChatState.briefViewModel(brief).usesDefaults, false);
});

test("renders only the current conversation constraints when a raw brief contains memory", () => {
  const brief = {
    id: "brief-reloaded", status: "ready",
    data: {
      destination: "南京",
      trip_constraints: [{
        id: "c-hotpot", category: "food_preference",
        value_text: "吃火锅", polarity: "prefer", source: "conversation",
      }],
    },
    memory_context: {
      status: "succeeded",
      applied_facts: [{
        fact_id: "f-pace", category: "travel_pace",
        value_text: "不喜欢早起", source: "long_term_memory",
      }],
    },
  };

  const view = ChatState.briefViewModel(brief);
  assert.deepEqual(view.preferences, [["餐饮 · 偏好", "吃火锅"]]);
  assert.equal(view.usesDefaults, false);
});

test("explains an explicit avoid constraint as an exclusion", () => {
  const avoid = ChatState.constraintPresentation({
    category: "attraction_preference", value_text: "老门东", polarity: "avoid",
  });
  assert.deepEqual(avoid, {
    tone: "avoid", badge: "本次避开", summaryLabel: "避开",
    effect: "规划时将排除，不纳入候选行程",
    excludeAction: "本次允许安排", restoreAction: "恢复避开",
  });
  assert.deepEqual(ChatState.briefViewModel({
    status: "ready",
    data: { trip_constraints: [{ category: "attraction_preference", value_text: "老门东", polarity: "avoid" }] },
  }).preferences, [["景点 · 避开", "老门东"]]);
});

test("shows a thinking item only while a chat run is awaiting its response", () => {
  let state = ChatState.initialState();
  state.runs["chat-run"] = {
    id: "chat-run", kind: "chat", status: "queued",
    created_at: "2026-07-23T10:00:01Z",
  };
  assert.deepEqual(
    ChatState.activityItems(state).map(item => item.key),
    ["chat-thinking:chat-run"],
  );
  state = ChatState.applyEvent(state, "chat-run", {
    kind: "custom", sequence: 1,
    payload: { kind: "run.status", status: "succeeded" },
  });
  assert.deepEqual(ChatState.activityItems(state), []);
});

test("ignores legacy child run creation events", () => {
  let state = ChatState.initialState();
  state = ChatState.applyEvent(state, "chat-run", {
    kind: "custom",
    sequence: 1,
    payload: {
      kind: "run.created",
      run: { id: "plan-run", kind: "travel_plan", status: "queued", request_snapshot: { destination: "南京" } },
    },
  });
  assert.equal(state.runs["plan-run"], undefined);
});

test("keeps background tip enrichment out of the conversation timeline", () => {
  const state = ChatState.initialState();
  state.runs["tips-run"] = {
    id: "tips-run", kind: "spot_tips", status: "running",
    created_at: "2026-07-23T10:00:00Z",
  };
  assert.deepEqual(ChatState.activityItems(state), []);
});

test("keeps a waiting interaction after the following status event", () => {
  let state = ChatState.initialState();
  state.runs["run-waiting"] = { id: "run-waiting", status: "running" };
  state = ChatState.applyEvent(state, "run-waiting", {
    kind: "custom",
    sequence: 3,
    payload: {
      kind: "run.waiting_user",
      interaction_id: "interaction-1",
      question: "请补充出行日期",
    },
  });
  state = ChatState.applyEvent(state, "run-waiting", {
    kind: "custom",
    sequence: 4,
    payload: { kind: "run.status", status: "waiting_user" },
  });
  assert.equal(state.runs["run-waiting"].status, "waiting_user");
  assert.equal(
    state.runs["run-waiting"].pending_interaction.interaction_id,
    "interaction-1",
  );
  assert.equal(
    state.runs["run-waiting"].pending_interaction.question,
    "请补充出行日期",
  );
});

test("clears a waiting interaction when the run resumes", () => {
  let state = ChatState.initialState();
  state.runs["run-waiting"] = {
    id: "run-waiting",
    status: "waiting_user",
    pending_interaction: { interaction_id: "interaction-1" },
  };
  state = ChatState.applyEvent(state, "run-waiting", {
    kind: "custom",
    sequence: 5,
    payload: { kind: "run.status", status: "running" },
  });
  assert.equal(state.runs["run-waiting"].pending_interaction, null);
});

test("planning failure removes streamed acknowledgement and stays a planning timeline", () => {
  let state = ChatState.initialState();
  state.runs.chat = { id: "chat", kind: "chat", status: "running" };
  state = ChatState.applyEvent(state, "chat", {
    kind: "messages", payload: { delta: "好的，马上规划。" },
  });
  state = ChatState.applyEvent(state, "chat", {
    kind: "custom", sequence: 1,
    payload: { kind: "planning_run.progress", stage: "optimizer", label: "正在编排行程" },
  });
  state = ChatState.applyEvent(state, "chat", {
    kind: "custom", sequence: 2,
    payload: { kind: "run.status", status: "failed" },
  });
  assert.equal(state.messages["assistant:chat"], undefined);
  assert.deepEqual(ChatState.activityItems(state).map(item => item.key), ["run:chat"]);
});

test("submitting a brief removes its confirmation card immediately", () => {
  let state = ChatState.initialState();
  state.briefs.brief = { id: "brief", status: "ready", data: { destination: "上海" } };
  state = ChatState.applyEvent(state, "chat", {
    kind: "custom", sequence: 1,
    payload: {
      kind: "planning_brief.submitted", brief_id: "brief",
      status: "submitted", summary: { destination: "上海" }, missing_fields: [],
    },
  });
  assert.deepEqual(ChatState.activityItems(state), []);
});

test("labels submitted planning briefs accurately", () => {
  assert.equal(ChatState.planningBriefStatusLabel("collecting"), "信息收集中");
  assert.equal(ChatState.planningBriefStatusLabel("ready"), "等待确认");
  assert.equal(ChatState.planningBriefStatusLabel("submitted"), "已提交");
});

test("prioritizes conversation attention that needs the user", () => {
  const item = {
    status: "active",
    has_waiting_user: true,
    has_ready_brief: true,
    has_active_planning: true,
    has_unread_completed: true,
  };
  assert.deepEqual(ChatState.conversationAttention(item), {
    kind: "waiting-user", label: "待你回复", ariaLabel: "规划正在等待你的回复",
  });
  item.has_waiting_user = false;
  assert.equal(ChatState.conversationAttention(item).kind, "ready-brief");
  item.has_ready_brief = false;
  assert.equal(ChatState.conversationAttention(item).kind, "planning");
  item.has_active_planning = false;
  assert.equal(ChatState.conversationAttention(item).kind, "unread");
});

test("archive state suppresses planning and unread attention", () => {
  assert.deepEqual(ChatState.conversationAttention({
    status: "archived", has_waiting_user: true, has_unread_completed: true,
  }), { kind: "archived", label: "已归档", ariaLabel: "对话已归档" });
});

test("only polls and marks a loaded conversation while the page is visible", () => {
  assert.equal(ChatState.shouldPollConversations("visible"), true);
  assert.equal(ChatState.shouldPollConversations("hidden"), false);
  assert.equal(ChatState.shouldMarkConversationViewed("visible", "conversation-1", "conversation-1"), true);
  assert.equal(ChatState.shouldMarkConversationViewed("hidden", "conversation-1", "conversation-1"), false);
  assert.equal(ChatState.shouldMarkConversationViewed("visible", "conversation-2", "conversation-1"), false);
  assert.equal(ChatState.shouldMarkConversationViewed("visible", "", "conversation-1"), false);
});

test("projects messages, briefs, and failed chat retries without legacy child runs", () => {
  let state = ChatState.initialState();
  state = ChatState.upsertMessage(state, {
    id: "message-1", role: "user", content: "规划云南",
    sequence: 1, created_at: "2026-07-23T10:00:00Z",
  });
  state.briefs["brief-1"] = {
    id: "brief-1", status: "ready", data: { destination: "云南" },
    created_at: "2026-07-23T10:00:01Z",
  };
  state.runs["chat-run"] = {
    id: "chat-run", kind: "chat", created_at: "2026-07-23T10:00:02Z",
  };
  state.runs["failed-chat-run"] = {
    id: "failed-chat-run", kind: "chat", status: "failed",
    created_at: "2026-07-23T10:00:02.5Z",
  };
  state.runs["plan-run"] = {
    id: "plan-run", kind: "travel_plan", status: "queued",
    created_at: "2026-07-23T10:00:03Z",
  };
  assert.deepEqual(
    ChatState.activityItems(state).map(item => item.key),
    ["message:message-1", "brief:brief-1", "chat-failure:failed-chat-run"],
  );
});

test("only promotes a ready brief into the activity timeline", () => {
  const build = () => {
    let state = ChatState.initialState();
    state = ChatState.upsertMessage(state, {
      id: "m", role: "assistant", content: "已整理",
      sequence: 2, created_at: "2026-07-23T10:00:00Z",
    });
    state.briefs.b = {
      id: "b", status: "collecting", data: {},
      created_at: "2026-07-23T10:00:01Z",
      updated_at: "2026-07-23T10:05:00Z",
    };
    state.runs.r = {
      id: "r", kind: "travel_plan", status: "queued",
      created_at: "2026-07-23T10:00:02Z",
    };
    return state;
  };
  const before = build();
  assert.deepEqual(ChatState.activityItems(before).map(item => item.key), ["message:m"]);
  before.briefs.b = { ...before.briefs.b, status: "ready", updated_at: "2026-07-23T10:10:00Z" };
  assert.deepEqual(
    ChatState.activityItems(before).map(item => item.key),
    ["message:m", "brief:b"],
  );
});

test("uses conversation sequence for live assistant messages without timestamps", () => {
  let state = ChatState.initialState();
  state = ChatState.upsertMessage(state, {
    id: "user-1", role: "user", sequence: 1,
    created_at: "2026-07-23T10:00:00Z",
  });
  state = ChatState.upsertMessage(state, {
    id: "assistant-1", role: "assistant", sequence: 2,
  });
  state = ChatState.upsertMessage(state, {
    id: "user-2", role: "user", sequence: 3,
    created_at: "2026-07-23T10:02:00Z",
  });
  assert.deepEqual(
    ChatState.activityItems(state)
      .filter(item => item.type === "message")
      .map(item => item.entityId),
    ["user-1", "assistant-1", "user-2"],
  );
});

test("maps internal task-tool progress onto the parent chat run", () => {
  let state = ChatState.initialState();
  state.runs.r = { id: "r", kind: "chat", status: "running" };
  const progress = (sequence, stage) => {
    state = ChatState.applyEvent(state, "r", {
      kind: "custom", sequence,
      payload: { kind: "planning_run.progress", stage, label: stage },
    });
  };
  progress(1, "planner");
  progress(2, "reviewer");
  progress(3, "time_check");
  progress(4, "planner");
  assert.equal(state.runs.r.product_stage, "compose");
  assert.equal(state.runs.r.journey_step_index, 4);
  assert.equal(state.runs.r.internal_stage, "time_check");
  assert.deepEqual(state.runs.r.completed_product_stages, ["understand", "discover"]);
  progress(5, "meal_search");
  progress(6, "reviewer");
  assert.equal(state.runs.r.product_stage, "polish");
  assert.equal(state.runs.r.journey_step_index, 5);
  assert.equal(state.runs.r.internal_stage, "meal_search");
});

test("keeps legacy retry runs out of the activity timeline", () => {
  const state = ChatState.initialState();
  state.runs.failed = {
    id: "failed", kind: "travel_plan", status: "failed",
    created_at: "2026-07-23T10:00:00Z",
  };
  state.runs.retry = {
    id: "retry", kind: "travel_plan", status: "queued",
    retry_of_run_id: "failed", created_at: "2026-07-23T10:00:01Z",
  };
  const runs = ChatState.activityItems(state).filter(item => item.type === "run");
  assert.equal(runs.length, 0);
});

test("chooses safe structured controls with a text fallback", () => {
  assert.equal(ChatState.interactionInputKind({
    question: "请补充 start_date、end_date",
    missing_fields: ["start_date", "end_date"],
    input_schema: { type: "string" },
  }), "date-range");
  assert.equal(ChatState.interactionInputKind({
    question: "选择节奏",
    input_schema: { enum: ["舒缓", "紧凑"] },
  }), "single-choice");
  assert.equal(ChatState.interactionInputKind({
    question: "选择偏好",
    input_schema: { type: "array", items: { enum: ["美食", "人文"] } },
  }), "multi-choice");
  assert.equal(ChatState.interactionInputKind({
    question: "还有什么想补充？",
    input_schema: { type: "object", unsafe: "<script>" },
  }), "text");
});

test("builds a ready brief summary with explicit defaults", () => {
  const view = ChatState.briefViewModel({
    status: "ready",
    data: {
      destination: "云南",
      start_date: "2026-10-01",
      end_date: "2026-10-05",
      food_preference: "清淡",
    },
    missing_fields: [],
  });
  assert.equal(view.destination, "云南");
  assert.equal(view.dateLabel, "2026-10-01 — 2026-10-05");
  assert.equal(view.usesDefaults, true);
  assert.deepEqual(view.preferences, [["餐饮", "清淡"]]);
});

test("completed duration uses persisted execution times across history restores", () => {
  const run = {status:"succeeded",created_at:"2026-09-05T10:00:00Z",started_at:"2026-09-05T10:00:10Z",finished_at:"2026-09-05T10:02:15Z"};
  assert.equal(ChatState.runElapsedSeconds(run, Date.parse("2026-09-19T10:00:00Z")),125);
  assert.equal(ChatState.runElapsedSeconds(run, Date.parse("2026-10-19T10:00:00Z")),125);
  assert.equal(ChatState.formatRunDuration(125),"2分5秒");
});

test("terminal events freeze elapsed time before the final run fetch returns", () => {
  let state=ChatState.initialState();
  state.runs.r={id:"r",status:"running",started_at:"2026-09-05T10:00:00Z"};
  state=ChatState.applyEvent(state,"r",{kind:"custom",sequence:1,created_at:"2026-09-05T10:01:00Z",payload:{kind:"run.status",status:"succeeded"}});
  state=ChatState.applyEvent(state,"r",{kind:"end",sequence:2,created_at:"2026-09-05T10:01:02Z",payload:{status:"succeeded"}});
  assert.equal(ChatState.runElapsedSeconds(state.runs.r, Date.parse("2026-09-19T10:00:00Z")),60);
});

test("missing or invalid terminal timestamps never count until today", () => {
  for (const status of ["succeeded","failed","cancelled"]) {
    assert.equal(ChatState.runElapsedSeconds({status,created_at:"2026-09-05T10:00:00Z",finished_at:"bad"}),null);
  }
  assert.equal(ChatState.runElapsedSeconds({status:"succeeded",started_at:"bad",created_at:"2026-09-05T10:00:00Z",finished_at:"2026-09-05T10:00:05Z"}),5);
  assert.equal(ChatState.formatRunDuration(null),"");
});

test("running clock advances and waiting clock uses the pause timestamp", () => {
  const run={status:"running",started_at:"2026-09-05T10:00:00Z",updated_at:"2026-09-05T10:00:30Z"};
  assert.equal(ChatState.runElapsedSeconds(run,Date.parse("2026-09-05T10:00:45Z")),45);
  assert.equal(ChatState.runElapsedSeconds({...run,status:"waiting_user"},Date.parse("2026-09-19T10:00:00Z")),30);
});

test("references select exact versions even with identical destination and dates", () => {
  const base = {destination:"南京",start_date:"2026-09-06",end_date:"2026-09-08"};
  const first = ChatState.itineraryReference({...base,id:"first",version:1});
  const revised = ChatState.itineraryReference({...base,itinerary_id:"revision",version:2});
  assert.equal(first.title, "南京 · 3日");
  assert.match(revised.label, /V2/);
  assert.equal(ChatState.itineraryMessage("第二天轻松一点", revised, "other-open-plan").related_itinerary_id, "revision");
  assert.equal(ChatState.itineraryMessage("几点出发？", first).related_itinerary_id, "first");
  assert.match(ChatState.itineraryMessage("第二天轻松一点", revised).content, /^@南京 · 3日.*V2\n第二天轻松一点$/);
  assert.deepEqual(ChatState.itineraryMessage("普通聊天", null, null), {content:"普通聊天"});
  assert.equal(ChatState.itineraryMessage("继续聊", null, "open-plan").related_itinerary_id, "open-plan");
});

test("mention query respects caret, Chinese input, email and selection boundaries", () => {
  assert.deepEqual(ChatState.itineraryMentionQuery("看看@南京 后面的文字", 5), {start:2,end:5,query:"南京"});
  assert.deepEqual(ChatState.itineraryMentionQuery("@", 1), {start:0,end:1,query:""});
  assert.equal(ChatState.itineraryMentionQuery("hi@example.com", 14), null);
  assert.equal(ChatState.itineraryMentionQuery("@南京 今天", 6), null);
  assert.deepEqual(ChatState.itineraryMentionQuery("@南京 @苏州", 7), {start:4,end:7,query:"苏州"});
});


test("unselected @ text must not silently target the open itinerary", () => {
  assert.equal(ChatState.hasUnresolvedItineraryMention("请看看@南京 第二天"), true);
  assert.equal(ChatState.hasUnresolvedItineraryMention("@"), true);
  assert.equal(ChatState.hasUnresolvedItineraryMention("联系 hi@example.com"), false);
  assert.equal(ChatState.hasUnresolvedItineraryMention("第二天轻松一点"), false);
});


test("clarification uses declared fields and validates serialized replies", () => {
  assert.equal(ChatState.interactionInputKind({question:"这个日期想吃什么？"}), "text");
  assert.equal(ChatState.interactionInputKind({input_schema:{enum:[{}, 1]}}), "text");
  const dates={missing_fields:["start_date","end_date"]};
  assert.throws(()=>ChatState.interactionAnswer(dates,{start:"2026-10-02",end:"2026-10-01"}), /结束日期/);
  assert.equal(ChatState.interactionAnswer(dates,{start:"2026-10-01",end:"2026-10-03"}), "开始日期：2026-10-01；结束日期：2026-10-03");
  assert.equal(ChatState.interactionAnswer({input_schema:{type:"array",items:{enum:["美食","人文"]}}},{choices:["人文","伪造选项"]}), "人文");
  assert.throws(()=>ChatState.interactionAnswer({}, {text:" "}), /请填写/);
  assert.doesNotMatch(ChatState.interactionQuestion({question:"候选池未收录用户点名景点"}), /候选池|用户点名/);
});


test("single end date and invalid calendar dates are handled explicitly", () => {
  assert.equal(ChatState.interactionAnswer({missing_fields:["end_date"],input_schema:{format:"date"}}, {end:"2026-10-03"}), "结束日期：2026-10-03");
  assert.throws(()=>ChatState.interactionAnswer({input_schema:{format:"date-range"}}, {start:"2026-02-31",end:"2026-03-05"}), /有效/);
});

test("a saved itinerary never flashes a second, temporary assistant draft", () => {
  let state = ChatState.initialState();
  const complete = {
    kind: "chat.message.completed", message_id: "m1", related_itinerary_id: "p1",
    content: "行程已生成", sequence: 2,
  };
  const events = [
    { kind: "custom", payload: { kind: "planning.itinerary_created", itinerary_id: "p1" } },
    { kind: "custom", payload: complete },
    { kind: "messages", payload: { delta: "临时内容" } },
    { kind: "custom", payload: complete },
  ];
  for (const [i, event] of events.entries()) {
    state = ChatState.applyEvent(state, "r1", { ...event, sequence: i + 1 });
    assert.equal(state.cursors.r1, i + 1);
    if (i > 0) assert.deepEqual(state.messageOrder, ["m1"]);
  }
  assert.equal(state.messages.m1.related_itinerary_id, "p1");
});
