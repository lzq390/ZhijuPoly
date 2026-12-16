"""Instrument the pinned isolated test image at its existing native async boundaries."""


def patch_source(name, source):
    def replace(old, new):
        nonlocal source
        if source.count(old) != 1:
            raise ValueError(f"Unexpected action timing anchor in {name}: {old[:70]}")
        source = source.replace(old, new)

    def span(label, expression):
        replace(expression, f'await actionSpan("{label}", () => {expression.removeprefix("await ")})')

    if name == "server":
        replace(".use(withToolTurn)", ".use(withToolTurn)\n        .use(traceChatRequest)")
        imports = "traceChatRequest"
    elif name == "session-index":
        span("create_session_record_and_index", 'await Storage.write(["session", Instance.project.id, result.id], result)')
        replace('    Bus.publish(Event.Created, {', '    actionMark("session_durable")\n    Bus.publish(Event.Created, {')
        span("write_user_record_and_index", 'await Storage.write(["message", msg.sessionID, msg.id], msg)')
        replace('    return msg\n  })', '    if (msg.role === "user") userMessagePublished()\n    return msg\n  })')
        imports = "actionSpan, actionMark, userMessagePublished"
    elif name == "prompt":
        replace('    const session = await Session.get(input.sessionID)\n    await SessionRevert.cleanup(session)',
                '    actionMark("enter_prompt")\n    const session = await actionSpan("load_prompt_session", () => Session.get(input.sessionID))\n'
                '    await actionSpan("session_revert_cleanup", () => SessionRevert.cleanup(session))')
        # This anchor is scoped to createUserMessage; other calls to Agent.get serve later model work.
        replace('async function createUserMessage(input: PromptInput) {\n    const agent = await Agent.get(input.agent ?? (await Agent.defaultAgent()))',
                'async function createUserMessage(input: PromptInput) {\n    actionMark("begin_user_message")\n'
                '    const agent = await actionSpan("resolve_agent", async () => Agent.get(input.agent ?? (await Agent.defaultAgent())))')
        span("allocate_message_id", 'await MessageV2.nextMessageID(input.sessionID, input.messageID)')
        replace('    await Session.updateMessage(info)\n    for (const part of parts)',
                '    actionMark("user_message_prepared")\n    await Session.updateMessage(info)\n    for (const part of parts)')
        imports = "actionSpan, actionMark"
    elif name == "records":
        span("records_init_mkdir", 'await fs.mkdir(layout.roots.records, { recursive: true })')
        replace('await Bun.file(layout.schema)\n      .json()',
                'await actionSpan("records_read_schema", () => Bun.file(layout.schema).json())')
        replace('const read = async <T>(target: string) => {\n      using _ = await Lock.read(target)',
                'const read = async <T>(target: string) => {\n      using _ = await actionSpan("records_read_lock", () => Lock.read(target))')
        # Other mutating methods acquire the same lock. Scope the anchor to the write primitive.
        replace('using _ = await Lock.write(target)\n      await fs.mkdir(path.dirname(target), { recursive: true })',
                'using _ = await actionSpan("records_write_lock", () => Lock.write(target))\n'
                '      await actionSpan("records_write_mkdir", () => fs.mkdir(path.dirname(target), { recursive: true }))')
        span("records_write_json", 'await Bun.write(target, JSON.stringify(content, null, 2))')
        replace('return load<T>(target)', 'return actionSpan("records_read_json", () => load<T>(target))')
        replace('=> read<SessionOwner>(layout.index.session(sessionID))',
                '=> actionSpan("resolve_session_owner", () => read<SessionOwner>(layout.index.session(sessionID)))')
        replace('=> read<MessageOwner>(layout.index.message(messageID))',
                '=> actionSpan("resolve_message_owner", () => read<MessageOwner>(layout.index.message(messageID)))')
        imports = "actionSpan"
    elif name == "message-v2":
        span("list_message_ids", 'await Array.fromAsync(await Storage.list(["message", sessionID]))')
        # Keep the for-await expression inside the original generator; await/iteration order stays intact.
        source = source.replace('() => Array.fromAsync(await Storage.list(', 'async () => Array.fromAsync(await Storage.list(')
        span("read_message_record", 'await Storage.read<MessageV2.Info>(["message", input.sessionID, input.messageID])')
        span("list_part_ids", 'await Storage.list(["part", messageID])')
        span("read_part_record", 'await Storage.read<MessageV2.Part>(item)')
        imports = "actionSpan"
    else:
        return source
    return f'import {{ {imports} }} from "/m3-code/action-trace.mjs"\n' + source
