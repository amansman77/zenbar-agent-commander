// App integration tests covering the shell: which surface the app opens on, desktop vs mobile
// navigation, and the conversation list.
//
// The fetch mock, fixture data and shared setup live in test/appHarness.

import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { fetchMock, fixtures, renderApp, resetAppTest } from "./test/appHarness";

describe("App", () => {
  beforeEach(resetAppTest);

  it("shows the conversation view by default on desktop", async () => {
    // Desktop parity with mobile: conversations are the landing surface, and
    // the chat components rendered here are the same ones the mobile shell
    // uses (so pipelines/skills/prompt pickers exist on both by construction).
    window.localStorage.clear();

    renderApp();

    expect(await screen.findByText("Conversations")).toBeInTheDocument();
    // The project workspace is reachable, but not what desktop opens on.
    expect(screen.queryByText("Task Detail")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "프로젝트" }));
    expect(await screen.findByText("Task Detail")).toBeInTheDocument();
  });

  it("opens a general conversation without any registered project", async () => {
    window.localStorage.clear();
    renderApp();

    fireEvent.click(await screen.findByRole("button", { name: "새 대화" }));
    fireEvent.click(screen.getByRole("button", { name: /프로젝트 없이 시작/ }));

    await waitFor(() => {
      const creation = fetchMock.mock.calls.find(([url, init]) =>
        String(url).endsWith("/conversations") && init?.method === "POST"
      );
      expect(JSON.parse(String(creation?.[1]?.body))).toEqual({ project_id: null });
    });
    expect(await screen.findByRole("button", { name: "삭제" })).toBeInTheDocument();
  });

  it("renders Web Commander shell", async () => {
    renderApp();

    expect(await screen.findByText("Web Commander")).toBeInTheDocument();
    expect(screen.getByText("Projects")).toBeInTheDocument();
    expect(screen.getByText("Tasks")).toBeInTheDocument();
    expect(screen.getByText("Task Detail")).toBeInTheDocument();
  });

  it("uses mobile navigation flow under 768px", async () => {
    Object.defineProperty(window, "innerWidth", { writable: true, configurable: true, value: 390 });
    window.dispatchEvent(new Event("resize"));

    fixtures.tasks = [
      {
        id: "task-1",
        project_id: "project-1",
        title: "Mobile task",
        status: "completed",
        execution_mode: "plan",
        workspace_type: "branch",
        workspace_ref: "task/mobile-task-a1b2",
        workspace_path: "/tmp/workspace",
        runtime_session_id: "mock-task-1",
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString()
      }
    ];
    fixtures.taskDetail = {
      ...fixtures.tasks[0],
      prompt: "Create plan",
      project: fixtures.projects[0],
      approvals: [],
      latest_diff: { files_changed: [], summary: "", raw_diff: null },
      pending_interaction_type: null,
      pending_request_id: null,
      pending_request_payload_json: null,
      pending_questions: []
    };
    fixtures.taskEvents = [
      {
        id: "event-mobile",
        task_id: "task-1",
        seq: 1,
        type: "plan_delta",
        message: "delta",
        payload_json: { delta: "Mobile plan output." },
        created_at: new Date().toISOString()
      }
    ];

    renderApp();

    fireEvent.click(screen.getByRole("button", { name: "예약 작업" }));
    expect(await screen.findByText("예약된 작업이 없습니다.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "뒤로" }));

    // Mobile opens on Conversations; step into the Projects screen first.
    fireEvent.click(await screen.findByRole("button", { name: "Projects" }));
    fireEvent.click((await screen.findAllByRole("button", { name: "새 프로젝트" }))[1]);
    fireEvent.change(screen.getByLabelText("Project name"), { target: { value: "agent-commander" } });
    fireEvent.change(screen.getByLabelText("Repository path"), { target: { value: "/Users/hosung/Workspace/zenbar/agent-commander" } });
    fireEvent.change(screen.getByLabelText("Default branch"), { target: { value: "main" } });
    fireEvent.click(screen.getByRole("button", { name: "Create project" }));

    fireEvent.click(await screen.findByRole("button", { name: /agent-commander/i }));
    expect(await screen.findByText("Tasks")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /mobile task/i }));
    expect(await screen.findByText("Input prompt")).toBeInTheDocument();
    expect(await screen.findByText("Log")).toBeInTheDocument();
  });

  it("shows only the preview-count conversations per project until 더보기 is tapped", async () => {
    // Regression/feature test: the conversations list is polled repeatedly
    // while the dashboard is open, but a project with many conversations
    // only shows the first few by default -- the rest used to be fetched
    // and thrown away on every single poll. Now the default fetch itself
    // is capped server-side (preview_count), with the true total (for the
    // "더보기 (N)" label) coming from a separate, much smaller endpoint,
    // and the full list only fetched once the user actually asks for it.
    window.localStorage.setItem(
      "zenbar:lastView",
      JSON.stringify({
        mobileScreen: "conversations",
        desktopView: "chat",
        selectedConversationId: null,
        selectedProjectId: null,
        selectedTaskId: null
      })
    );
    const allFive = Array.from({ length: 5 }, (_, i) => ({
      id: `conv-${i}`,
      title: `Conversation ${i}`,
      last_message: null,
      project_id: "project-1",
      project_name: "agent-commander",
      task_id: null,
      task_status: null,
      updated_at: new Date(2026, 0, 1, 0, i).toISOString(),
      last_response_at: null,
      is_unread: false
    })).reverse(); // most-recently-updated first, matching the real endpoint's ordering
    fixtures.conversations = allFive;
    fixtures.conversationCounts = { "project-1": 5 };

    renderApp();

    expect(await screen.findByText("Conversation 4")).toBeInTheDocument();
    expect(screen.getByText("Conversation 3")).toBeInTheDocument();
    expect(screen.getByText("Conversation 2")).toBeInTheDocument();
    // Preview caps at 3 -- the older two aren't rendered (and, before the
    // 더보기 tap, were never actually fetched either).
    expect(screen.queryByText("Conversation 1")).not.toBeInTheDocument();
    expect(screen.queryByText("Conversation 0")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "더보기 (2)" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "더보기 (2)" }));

    expect(await screen.findByText("Conversation 1")).toBeInTheDocument();
    expect(screen.getByText("Conversation 0")).toBeInTheDocument();
  });
  it("shows when the agent last replied in the conversation list, not updated_at", async () => {
    window.localStorage.setItem(
      "zenbar:lastView",
      JSON.stringify({
        mobileScreen: "conversations",
        desktopView: "chat",
        selectedConversationId: null,
        selectedProjectId: null,
        selectedTaskId: null
      })
    );
    fixtures.conversations = [
      {
        id: "conv-replied",
        title: "Replied conversation",
        last_message: "Done.",
        project_id: "project-1",
        project_name: "agent-commander",
        task_id: null,
        task_status: null,
        // Opening the conversation later moved updated_at; the list should
        // still show the reply's own time.
        updated_at: new Date(2025, 4, 6, 10, 0).toISOString(),
        last_response_at: new Date(2025, 2, 4, 21, 5).toISOString(),
        is_unread: false
      },
      {
        id: "conv-waiting",
        title: "Waiting conversation",
        last_message: "Do the thing",
        project_id: "project-1",
        project_name: "agent-commander",
        task_id: null,
        task_status: null,
        updated_at: new Date(2025, 4, 6, 9, 0).toISOString(),
        last_response_at: null,
        is_unread: false
      }
    ];
    fixtures.conversationCounts = { "project-1": 2 };

    renderApp();

    expect(await screen.findByText("마지막 응답 2025년 3월 4일 오후 9:05")).toBeInTheDocument();
    expect(screen.getAllByText(/^마지막 응답/)).toHaveLength(1);
  });
  it("delivers a scheduled result once when the dashboard reopens", async () => {
    const show = vi.fn();
    const original = Object.getOwnPropertyDescriptor(window, "Notification");
    class TestNotification {
      static permission = "granted";
      constructor(title: string, options: NotificationOptions) {
        show(title, options);
      }
    }
    Object.defineProperty(window, "Notification", { configurable: true, value: TestNotification });
    try {
      const now = Date.now();
      window.localStorage.setItem("zenbar:taskNotificationsEnabled", "true");
      window.localStorage.setItem("zenbar:scheduledNotificationsStart", String(now - 60_000));
      fixtures.conversations = [{
        id: "scheduled-conversation",
        title: "Listing check",
        task_status: "completed",
        last_message: "Listing is live.",
        last_scheduled_update_at: new Date(now - 10_000).toISOString(),
        updated_at: new Date(now - 10_000).toISOString(),
        is_unread: true,
      }];
      const first = renderApp();
      await waitFor(() => expect(show).toHaveBeenCalledWith(
        "[예약 작업 결과] Listing check",
        expect.objectContaining({ body: "Listing is live." }),
      ));
      first.unmount();

      window.localStorage.removeItem("zenbar:lastView");
      renderApp();
      expect(await screen.findByText("Listing check")).toBeInTheDocument();
      expect(show).toHaveBeenCalledTimes(1);
    } finally {
      if (original) Object.defineProperty(window, "Notification", original);
      else Reflect.deleteProperty(window, "Notification");
    }
  });

  describe("conversation detail", () => {
    it.each([
      ["claude", "Claude"],
      ["claude_api", "Claude (API 키)"],
      ["claude_oauth", "Claude (OAuth)"],
    ])("continues a finished Codex conversation on %s from the compose bar", async (engine, label) => {
      fixtures.runtimeEngines = {
        engines: [{ id: "codex", label: "Codex" }, { id: engine, label }],
        default_engine: "codex"
      };
      fixtures.runtimeModelsByEngine = {
        codex: { source: "runtime", models: [{ id: "default" }, { id: "gpt-6.2-sol" }] },
        [engine]: { source: "runtime", models: [{ id: "default" }, { id: "opus" }, { id: "sonnet" }] }
      };
      openConversation([], "task-1", { task_engine: "codex", task_model: "gpt-6.2-sol" });

      const picker = await screen.findByRole("combobox", { name: "엔진" });
      expect(picker).toHaveValue("codex");
      fireEvent.change(picker, { target: { value: engine } });
      expect(await screen.findByText(`다음 메시지부터 ${label}(으)로 전환`)).toBeInTheDocument();
      expect(await screen.findByRole("option", { name: "opus" })).toBeInTheDocument();

      fireEvent.change(screen.getByPlaceholderText("메시지를 입력하세요..."), { target: { value: "테스트도 추가해줘" } });
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
      await waitFor(() => {
        const call = fetchMock.mock.calls.find(([url, init]) =>
          new URL(String(url)).pathname.endsWith("/conversations/conv-1/messages") && init?.method === "POST");
        expect(JSON.parse(String(call?.[1]?.body))).toMatchObject({
          content: "테스트도 추가해줘", engine, model: "opus"
        });
      });
    });

    it("keeps the engine fixed while a turn is running", async () => {
      fixtures.runtimeEngines = {
        engines: [{ id: "codex", label: "Codex" }, { id: "claude", label: "Claude" }],
        default_engine: "codex"
      };
      openConversation([], "task-1", { task_status: "running", task_engine: "codex" });
      expect(await screen.findByText(/🧠 Codex/)).toBeInTheDocument();
      expect(screen.queryByRole("combobox", { name: "엔진" })).not.toBeInTheDocument();
    });

    function openConversation(
      messages: Record<string, unknown>[] = [],
      taskId: string | null = null,
      overrides: Record<string, unknown> = {}
    ) {
      // jsdom has no scrollIntoView; the conversation screen calls it on mount.
      Element.prototype.scrollIntoView = vi.fn();
      window.localStorage.setItem(
        "zenbar:lastView",
        JSON.stringify({
          mobileScreen: "conversations",
          desktopView: "chat",
          selectedConversationId: "conv-1",
          selectedProjectId: null,
          selectedTaskId: null
        })
      );
      const now = new Date().toISOString();
      fixtures.conversationDetail = {
        id: "conv-1",
        title: "New conversation",
        project_id: "project-1",
        project_name: "agent-commander",
        task_id: taskId,
        task_status: taskId ? "completed" : null,
        task_workspace_ref: null,
        task_base_branch: null,
        task_model: null,
        task_profile: null,
        task_engine: null,
        messages,
        created_at: now,
        updated_at: now,
        ...overrides
      };
      renderApp();
    }

    it("shows scheduled work separately and opens the originating conversation", async () => {
      const action = {
        id: "schedule-1",
        content: "Check the published listing",
        run_at: "2030-01-10T09:30:00Z",
        status: "pending",
        conversation_id: "conv-1",
        conversation_title: "New conversation",
        project_name: "agent-commander",
      };
      fixtures.scheduledActions = [action, {
        ...action,
        id: "schedule-2",
        content: "Review yesterday's report",
        status: "completed",
      }];
      openConversation([], "task-1");
      await screen.findByPlaceholderText("메시지를 입력하세요...");
      expect(screen.queryByRole("button", { name: "작업 예약" })).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: "예약 작업" }));
      expect(await screen.findByText(action.content)).toBeInTheDocument();
      expect(screen.getByText("완료")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "예약 취소" }));
      await waitFor(() => expect(screen.queryByText(action.content)).not.toBeInTheDocument());

      fireEvent.click(screen.getByRole("button", { name: "agent-commander / New conversation" }));
      expect(await screen.findByPlaceholderText("메시지를 입력하세요...")).toBeInTheDocument();
    });

    it.each(["list", "detail"])("confirms conversation deletion from the %s before sending a request", async (surface) => {
      fixtures.conversations = [{
        id: "conv-1", title: "New conversation", project_id: "project-1",
        project_name: "agent-commander", task_id: null, task_status: null,
      }];
      openConversation();
      const trigger = surface === "list"
        ? await screen.findByRole("button", { name: "대화 삭제" })
        : await screen.findByRole("button", { name: "삭제" });
      const deleteCalls = () => fetchMock.mock.calls.filter(([, init]) => init?.method === "DELETE");

      fireEvent.click(trigger);
      let dialog = screen.getByRole("dialog", { name: "대화를 삭제할까요?" });
      expect(within(dialog).getByText("New conversation")).toBeInTheDocument();
      expect(deleteCalls()).toHaveLength(0);
      fireEvent.click(within(dialog).getByRole("button", { name: "취소" }));
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      expect(deleteCalls()).toHaveLength(0);

      fireEvent.click(trigger);
      dialog = screen.getByRole("dialog", { name: "대화를 삭제할까요?" });
      fireEvent.click(within(dialog).getByRole("button", { name: "삭제" }));
      await waitFor(() => expect(deleteCalls()).toHaveLength(1));
      expect(String(deleteCalls()[0][0])).toMatch(/\/conversations\/conv-1$/);
    });

    it("offers the runtime's models when no profile is selected", async () => {
      openConversation();

      expect(await screen.findByRole("option", { name: "GPT-5.4" })).toBeInTheDocument();
      expect(screen.queryByText(/모델 목록을 불러오지 못함/)).not.toBeInTheDocument();
    });

    it("opens with five user messages and keeps replies with their prompts when paging", async () => {
      const turns = Array.from({ length: 12 }, (_, index) => ({
        id: `user-${index}`,
        conversation_id: "conv-1",
        role: "user",
        content: `Message ${index}`,
        created_at: new Date().toISOString(),
      }));
      const messages = turns.flatMap((user, index) => [
        user,
        { ...user, id: `progress-${index}`, role: "assistant", content: `Progress ${index}` },
        { ...user, id: `reply-${index}`, role: "assistant", content: `Reply ${index}` },
      ]);
      openConversation(messages);

      await screen.findByText("Message 11");
      expect(screen.queryByText("Message 6")).not.toBeInTheDocument();
      expect(screen.getAllByText(/^Message \d+$/)).toHaveLength(5);
      expect(screen.getAllByText(/^Reply \d+$/)).toHaveLength(5);
      expect(screen.getAllByRole("button", { name: /중간 응답 1개 보기/ })).toHaveLength(5);
      const intermediateRequests = () => fetchMock.mock.calls.filter(([url]) =>
        new URL(String(url)).pathname.endsWith("/intermediate-messages"));
      expect(intermediateRequests()).toHaveLength(0);
      fireEvent.click(screen.getAllByRole("button", { name: /중간 응답 1개 보기/ })[0]);
      await screen.findByText("Progress 7");
      expect(intermediateRequests()).toHaveLength(1);
      expect(screen.queryByText("Progress 8")).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: /중간 응답 1개 접기/ }));
      fireEvent.click(screen.getAllByRole("button", { name: /중간 응답 1개 보기/ })[0]);
      await screen.findByText("Progress 7");
      expect(intermediateRequests()).toHaveLength(1);
      fireEvent.click(screen.getByRole("button", { name: "이전 메시지 불러오기" }));

      await screen.findByText("Message 2");
      expect(screen.getByText("Reply 2")).toBeInTheDocument();
      expect(screen.queryByText("Message 1")).not.toBeInTheDocument();
      expect(screen.getAllByText(/^Message \d+$/)).toHaveLength(10);
      fireEvent.click(screen.getByRole("button", { name: "이전 메시지 불러오기" }));

      expect(await screen.findByText("Message 0")).toBeInTheDocument();
      expect(screen.getAllByText(/^Message \d+$/).map((element) => element.textContent))
        .toEqual(turns.map((message) => message.content));
      expect(screen.queryByRole("button", { name: "이전 메시지 불러오기" })).not.toBeInTheDocument();
    });

    it("says the model list is unavailable instead of hiding the picker", async () => {
      // What the API returns when it cannot reach the engine: only the
      // "default" placeholder, which the picker filters out. The picker used
      // to disappear without a word (2026-09-30, App Server down after a
      // reboot), which looked like a Codex update had removed it.
      fixtures.runtimeModels = { source: "fallback", models: [{ id: "default" }] };
      openConversation();

      expect(await screen.findByText(/모델 목록을 불러오지 못함/)).toBeInTheDocument();
      expect(screen.queryByRole("option", { name: "default" })).not.toBeInTheDocument();
    });

    it("renders an assistant reply as markdown and keeps a screenshot inside its list", async () => {
      const now = new Date().toISOString();
      const reply = [
        "## 결과",
        "",
        "**완료**했습니다. `npm test` 통과.",
        "",
        "- [x] 마이그레이션",
        "- 스크린샷: ![결과](https://example.com/shot.png)",
        "- 로그는 [PR](https://github.com/o/r/pull/1) 참고",
        "",
        "| 항목 | 상태 |",
        "| --- | --- |",
        "| API | OK |",
        "",
        "```ts",
        "const a = 1;",
        "```",
        "",
        "[악성](javascript:alert(1))"
      ].join("\n");
      openConversation([
        { id: "m1", conversation_id: "conv-1", role: "user", content: "**그대로** 보여야 함", created_at: now },
        { id: "m2", conversation_id: "conv-1", role: "assistant", content: reply, created_at: now }
      ]);

      expect(await screen.findByRole("heading", { name: "결과" })).toBeInTheDocument();
      expect(screen.getByText("완료").tagName).toBe("STRONG");
      expect(screen.getByText("npm test")).toHaveClass("inline-code");
      expect(screen.getByRole("checkbox")).toBeChecked();
      expect(screen.getByRole("cell", { name: "OK" })).toBeInTheDocument();
      expect(screen.getByText("const a = 1;").closest("pre")).toHaveClass("output-pre");
      // The screenshot becomes a thumbnail without splitting the list: all
      // three items stay in one <ul>.
      const shot = screen.getByRole("img", { name: "https://example.com/shot.png" });
      expect(shot.closest("ul")?.querySelectorAll(":scope > li")).toHaveLength(3);
      expect(screen.getByRole("link", { name: "PR" })).toHaveAttribute("target", "_blank");
      // react-markdown's URL sanitizer still applies to agent-written links.
      expect(screen.getByText("악성").closest("a")?.getAttribute("href") ?? "").not.toMatch(/javascript/i);
      // A user's own message is shown as typed, not rendered.
      expect(screen.getByText("**그대로** 보여야 함")).toBeInTheDocument();
    });

    it("renames the conversation from its header", async () => {
      openConversation();
      const patchCalls = () =>
        fetchMock.mock.calls.filter(([url, init]) => new URL(String(url)).pathname.endsWith("/conversations/conv-1") && init?.method === "PATCH");

      fireEvent.click(await screen.findByRole("button", { name: "제목 변경" }));
      const input = screen.getByRole("textbox", { name: "대화 제목" });
      expect(input).toHaveValue("New conversation");

      // Escape cancels without a request.
      fireEvent.change(input, { target: { value: "버려질 제목" } });
      fireEvent.keyDown(input, { key: "Escape" });
      expect(screen.queryByRole("textbox", { name: "대화 제목" })).not.toBeInTheDocument();
      expect(screen.getByText("New conversation")).toBeInTheDocument();

      // Enter while an IME is still composing is the syllable being
      // committed, not a save.
      fireEvent.click(screen.getByRole("button", { name: "제목 변경" }));
      const editing = screen.getByRole("textbox", { name: "대화 제목" });
      fireEvent.change(editing, { target: { value: "  배포 점검  " } });
      fireEvent.keyDown(editing, { key: "Enter", isComposing: true });
      expect(screen.getByRole("textbox", { name: "대화 제목" })).toBeInTheDocument();
      expect(patchCalls()).toHaveLength(0);

      fireEvent.keyDown(editing, { key: "Enter" });
      expect(await screen.findByText("배포 점검")).toBeInTheDocument();
      expect(patchCalls()).toHaveLength(1);
      expect(JSON.parse(String(patchCalls()[0][1]?.body))).toEqual({ title: "배포 점검" });
    });

    it("shows when each message was sent or received", async () => {
      const sent = new Date();
      sent.setHours(9, 5, 0, 0);
      const earlier = new Date(sent);
      earlier.setDate(earlier.getDate() - 1);
      earlier.setHours(21, 40, 0, 0);
      openConversation([
        { id: "m1", conversation_id: "conv-1", role: "user", content: "질문", created_at: earlier.toISOString() },
        { id: "m2", conversation_id: "conv-1", role: "assistant", content: "답변", created_at: sent.toISOString() }
      ]);

      const today = await screen.findByText("오전 9:05");
      expect(today.tagName).toBe("TIME");
      expect(today).toHaveAttribute("dateTime", sent.toISOString());
      expect(
        screen.getByText(`${earlier.getMonth() + 1}월 ${earlier.getDate()}일 오후 9:40`)
      ).toBeInTheDocument();
    });

    it("copies a message's original text, markdown source included", async () => {
      const now = new Date().toISOString();
      const reply = "## 결과\n\n- **완료**\n- `npm test` 통과";
      openConversation([
        { id: "m1", conversation_id: "conv-1", role: "user", content: "요청\n두 줄", created_at: now },
        { id: "m2", conversation_id: "conv-1", role: "assistant", content: reply, created_at: now }
      ]);

      const buttons = await screen.findAllByRole("button", { name: "메시지 복사" });
      expect(buttons).toHaveLength(2);

      fireEvent.click(buttons[1]);
      expect(await screen.findByRole("button", { name: "복사됨" })).toBeInTheDocument();
      expect(navigator.clipboard.writeText).toHaveBeenLastCalledWith(reply);

      fireEvent.click(buttons[0]);
      await waitFor(() => expect(navigator.clipboard.writeText).toHaveBeenLastCalledWith("요청\n두 줄"));
    });
  });
});
