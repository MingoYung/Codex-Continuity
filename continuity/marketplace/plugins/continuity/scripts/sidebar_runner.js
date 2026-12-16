// Returned as executable code for the receiving chat's desktop tools.
// The Python ledger saves the two starting slots before the first mutation.
const { parent, child, command } = /*HANDOFF_PARAMETERS*/;
async function nativeTool(name, args) {
  const result = await tools["mcp__codex_app__" + name](args);
  if (result.isError) throw new Error("桌面工具未成功：" + name);
  return JSON.parse(result.content[0].text);
}
async function picture() {
  const fetched = await Promise.allSettled([
    nativeTool("list_threads", {limit: 50}), nativeTool("list_projects", {}),
    ...[parent, child].map(threadId => nativeTool("read_thread", {threadId, hostId: "local", includeTurns: false}))
  ]);
  for (const item of fetched) if (item.status === "rejected") throw item.reason;
  const [sidebar, projects, oldChat, newChat] = fetched.map(item => item.value);
  const result = {};
  for (const {thread} of [oldChat, newChat]) {
    const key = "codex:thread:local:" + thread.id;
    const section = sidebar.sections.find(s => !["threads","chats","projects"].includes(s.sectionId) && s.itemKeys.includes(key));
    const visible = [...sidebar.pinnedThreads, ...sidebar.threads].find(t => t.id === thread.id && t.hostId === "local");
    const project = visible ? visible.projectId : thread.projectId;
    const folder = projects.projects.find(p => p.projectId === project && p.hostId === "local");
    result[thread.id] = {title: thread.title, cwd: thread.cwd, hostId: thread.hostId,
      projectKnown: (visible && Object.hasOwn(visible, "projectId")) || Object.hasOwn(thread, "projectId"),
      project: project ?? null, projectPath: folder?.path ?? null, section: section?.sectionId ?? null,
      sectionNext: section?.itemKeys[section.itemKeys.indexOf(key) + 1] ?? null,
      chatsManual: sidebar.sidebarPreferences.sorting.chats === "manual",
      pinnedManual: sidebar.sidebarPreferences.sorting.pinned === "manual"};
  }
  return result;
}
let previous = "", repeated = 0;
for (let round = 0; round < 18; round++) {
  const value = encodeURIComponent(JSON.stringify(await picture())).replace(/'/g, "%27");
  let run = await tools.exec_command({cmd: command + " --view '" + value + "'", max_output_tokens: 1600});
  let output = run.output;
  while (run.session_id != null && run.exit_code == null) {
    run = await tools.write_stdin({session_id: run.session_id, chars: "", yield_time_ms: 1000});
    output += run.output;
  }
  if (run.exit_code !== 0) throw new Error("侧栏计划未能核实：" + output.slice(-250));
  const job = JSON.parse(output);
  if (job.state !== "pending" || !job.tool) { text(job); break; }
  if (!["set_thread_title", "move_thread_to_sidebar_section", "move_thread_to_project"].includes(job.tool)
      || ![parent, child].includes(job.arguments.threadId)) throw new Error("侧栏操作超出本次交接");
  const signature = JSON.stringify(job);
  if (signature === previous) {
    if (++repeated >= 3) { text({state:"unverified", message:"桌面尚未反映操作结果，保留进度。"}); break; }
    await new Promise(resolve => setTimeout(resolve, 400));
  } else {
    previous = signature; repeated = 0;
    await nativeTool(job.tool, job.arguments);
  }
  if (round === 17) text({state:"unverified", message:"侧栏尚待核对，工程已接手。"});
}
