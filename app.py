import json
import threading
from dataclasses import dataclass, field

import gradio as gr

import tool_registry
from chat_history import ChatHistory
from foundry import FoundryManager
from user_tools import load_tools

load_tools()
available_tools: list = tool_registry.get_tool_schemas()

try:
    with open("models.txt", "r") as f:
        models = [line.strip() for line in f if line.strip()]
except FileNotFoundError:
    print("models.txt not found. Please create the file and add model names, one per line.")
    print("Defaulting to smallest model: 'qwen2.5-0.5b.'")
    models = ["qwen2.5-0.5b"]

default_model = models[0]
manager: FoundryManager = FoundryManager()

@dataclass
class SessionContext:
    """A dataclass to hold serializable session context for the Gradio interface."""
    retain_loaded_models: bool = False
    pending_user_input: str = ""
    rebuild_history: bool = True  # Flag to indicate whether to rebuild the conversation history in the manager
    new_request: bool = True  # Flag to indicate whether this is a new model request


@dataclass
class RuntimeContext:
    """A dataclass to hold non-serializable runtime context for the Gradio interface."""
    history_manager: ChatHistory = field(default_factory=ChatHistory)
    stop_event: threading.Event = field(default_factory=threading.Event)


runtime_store = {}

def initialize_runtime(request: gr.Request):
    """Initialize the runtime context for the current session."""
    runtime_store[request.session_hash] = RuntimeContext()

def cleanup_runtime(request: gr.Request):
    """Clean up the runtime context for the current session."""
    assert request.session_hash is not None
    if request.session_hash in runtime_store:
        del runtime_store[request.session_hash]
    manager.unload_session(request.session_hash)

def get_runtime(request: gr.Request):
    """Get the runtime context for the current session."""
    if request.session_hash not in runtime_store:
        initialize_runtime(request)
    return runtime_store[request.session_hash]

def load_model(request: gr.Request, session: SessionContext, model_name: str, retain: bool = False):
    """Load a model into memory. If retain is False, unloads all other models except the one being loaded."""
    assert request.session_hash is not None
    session.rebuild_history = False
    manager.load_model(model_name, request.session_hash, retain)

    loaded_models_list = gr.Textbox(
        label="Loaded Models",
        value=", ".join(manager.loaded_model_names),
        interactive=False,
    )

    return loaded_models_list

def add_chunk_to_history(history: list[gr.MessageDict | gr.ChatMessage], chunk, last_chunk_type: str|None) -> tuple[list[gr.MessageDict | gr.ChatMessage], str]:
    """Add a chunk of model output to the conversation history.

    Returns a tuple containing the updated history and the type of the last chunk added.
    """
    if chunk["type"] == last_chunk_type:
        if type(history[-1]) == dict:
            history[-1]["content"] += chunk["content"]
        elif type(history[-1]) == gr.ChatMessage:
            history[-1].content += chunk["content"]
        print(chunk["content"], end="", flush=True)
    else:
        if type(history[-1]) == gr.ChatMessage:
            history[-1].metadata["status"] = "done"
        if chunk["type"] == "text":
            history.append({"role": "assistant", "content": chunk["content"]})
            print(chunk["content"], end="", flush=True)
        elif chunk["type"] == "tool_call_list":
            tool_calls = chunk["content"]
            history.append(gr.ChatMessage(
                role="assistant",
                content="\n".join(
                    f"Called tool {function_name} with arguments {arguments_json} (call ID: {call_id})"
                    for call_id, function_name, arguments_json in tool_calls
                ),
                metadata={"title": "Tool calls", "status": "pending"}
            ))
            print(f"\nTool calls: {tool_calls}", end="", flush=True)
        elif chunk["type"] == "reasoning":
            history.append(gr.ChatMessage(
                role="assistant",
                content=chunk["content"],
                metadata={"title": "Reasoning", "status": "pending"}
            ))
            print(f"\nReasoning: {chunk["content"]}", end="", flush=True)

    return history, chunk["type"]

def get_model_response(request: gr.Request, session: SessionContext, history: list[gr.MessageDict | gr.ChatMessage],
                       enabled_tools: list[str], user_role: str, tool_results: list[dict] | None = None):
    """Get a response from the currently loaded model based on transformed user input and any conversation history that needs to be restored.
    """
    runtime = get_runtime(request)
    runtime.stop_event.clear()

    assert request.session_hash is not None

    # Restore session settings if this function is being called for the first time in a new request. The manager may
    #  override the user's tool_choice setting, so this restores the setting for each new request.
    if session.new_request:
        manager.restore_settings(request.session_hash)
        session.new_request = False

    user_input_object = None
    if session.pending_user_input != "":
        user_input_object = {"role": user_role, "content": session.pending_user_input}
        history.append(user_input_object)
        session.pending_user_input = ""

        # If the user role is "system" or "developer," the message normally wouldn't be displayed in the UI. So, we add
        #  another message with "user" role but collapsed with the role in the metadata so that it can be displayed in
        #  the UI. Adding this in the metadata also makes it easy to remove these messages where needed in certain
        #  contexts.
        if user_role in ["system", "developer"]:
            history.append(gr.ChatMessage(
                role="user",
                content=user_input_object['content'],
                metadata={"title": f"{user_role.capitalize()} message", "status": "done"}
            ))

        yield history

    if session.rebuild_history:
        history_to_pass = history
        session.rebuild_history = False
    else:
        if user_input_object is not None:
            history_to_pass = [user_input_object]
        else:
            history_to_pass = []

    if user_role != "user":
        manager.add_message_without_responding(history_to_pass, request.session_hash)
        return

    print("Model response: ", end="", flush=True)

    tool_calls = []
    last_chunk_type = None
    for chunk in manager.get_model_response(history_to_pass, request.session_hash, tool_results=tool_results):
        if runtime.stop_event.is_set():
            break
        if chunk["type"] == "tool_call_list":
            tool_calls.extend(chunk["content"])
        history, last_chunk_type = add_chunk_to_history(history, chunk, last_chunk_type)
        yield history

    # If the model made tool calls, call the tools, create message items to pass to model and add to history, and get a new response from the model
    new_tool_results = []
    if len(tool_calls) > 0:
        tool_functions = tool_registry.get_tool_functions()
        for call_id, function_name, arguments_json in tool_calls:
            if type(history[-1]) == gr.ChatMessage:
                history[-1].metadata["status"] = "done"
            if runtime.stop_event.is_set():
                break
            try:
                arguments = json.loads(arguments_json)
                if arguments is None:
                    arguments = {}
                if function_name in [json.loads(t)["name"] for t in enabled_tools] and function_name in tool_functions:
                    print(f"\nCalling tool: {function_name} with arguments: {arguments}")
                    try:
                        new_tool_result_content = json.dumps(tool_functions[function_name](**arguments))
                        print(f"Tool output: {new_tool_result_content}")
                        result = {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": new_tool_result_content,
                        }
                        new_tool_results.append(result)
                    except Exception as e:
                        print(f"Error calling tool '{function_name}': {e}")
                        result = {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": f"Error calling tool '{function_name}': {e}"
                        }
                        new_tool_results.append(result)
                else:
                    print(f"Tool '{function_name}' not found.")
                    result = {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": f"Tool '{function_name}' not found."
                    }
                    new_tool_results.append(result)
            except json.JSONDecodeError as e:
                print(f"Error decoding arguments for tool '{function_name}': {e}")
                result = {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": f"Error decoding arguments for tool '{function_name}': {e}"
                }
                new_tool_results.append(result)
            history.append(result)

        # Get a new response from the model after the tool calls
        if not runtime.stop_event.is_set():
            yield from get_model_response(request, session, history, enabled_tools, user_role, tool_results=new_tool_results)

def stop_generation(request: gr.Request):
    """Stop the model generation process."""
    runtime = get_runtime(request)
    runtime.stop_event.set()

def store_user_input_and_clear(session: SessionContext, user_input: dict[str, list] | str):
    """Store the user input for later use. In the case of multimodal input, only the text portion is stored.
    Returns an empty string to clear the input field in the UI."""
    if isinstance(user_input, str):
        session.pending_user_input = user_input
    else:
        session.pending_user_input = str(user_input.get("text", ""))
    return "", session

def update_conversation_history(request: gr.Request):
    """Update the conversation history in the UI."""
    runtime = get_runtime(request)
    return runtime.history_manager.update_conversation_history()

def update_current_conversation(request: gr.Request, history):
    """Update the current conversation in the UI."""
    runtime = get_runtime(request)
    runtime.history_manager.update_current_conversation(history)

def load_new_conversation(request: gr.Request, session: SessionContext):
    """Load a new conversation in the UI."""
    assert request.session_hash is not None
    runtime = get_runtime(request)
    manager.load_new_session(request.session_hash)
    session.rebuild_history = False
    return runtime.history_manager.load_new_conversation()

def load_previous_conversation(request: gr.Request, session: SessionContext, index: int):
    """Load a previous conversation from the history in the UI."""
    assert request.session_hash is not None
    runtime = get_runtime(request)
    manager.load_new_session(request.session_hash)
    session.rebuild_history = True
    return runtime.history_manager.load_previous_conversation(index)

def toggle_tool_usage(tool_schema: dict, use_tool: bool):
    """Toggle the usage of a tool in the model's response generation."""
    if use_tool:
        if tool_schema not in available_tools:
            available_tools.append(tool_schema)
    else:
        available_tools.remove(tool_schema)

def toggle_tool_support(request: gr.Request):
    """Enable or disable the options for choosing tools based on whether the current model supports tool calling."""
    assert request.session_hash is not None

    active_model = manager.get_active_model(request.session_hash)
    if active_model is None:
        return gr.CheckboxGroup(interactive=False, value=None), gr.Radio(interactive=False)
    
    return (
        gr.CheckboxGroup(
            interactive = active_model.supports_tool_calling,
            value = [] if active_model.supports_tool_calling else None
        ),
        gr.Radio(
            interactive = active_model.supports_tool_calling
        )
    )

def update_tool_choice(request: gr.Request, tool_choice: str):
    """Update the tool choice setting for the current session."""
    assert request.session_hash is not None
    manager.update_tool_choice(request.session_hash, tool_choice)

def update_available_tools(request: gr.Request, available_tools: list[str]):
    """Update the available tools for the current session."""
    assert request.session_hash is not None
    manager.update_available_tools(request.session_hash, [json.loads(tool) for tool in available_tools])

def enable_new_request_flag(session: SessionContext):
    """Set the new_request flag in the session context to True."""
    session.new_request = True

def main():
    with gr.Blocks(title="Foundry Local Chat") as full_interface:
        session_state = gr.State(SessionContext())

        model_select = gr.Dropdown(
            label="Select Model",
            choices=models,
            interactive=True,
            value=default_model,
        )

        retain_checkbox = gr.Checkbox(
            label="Retain Loaded Models",
            value=session_state.value.retain_loaded_models,
            interactive=True,
        )

        loaded_models_list = gr.Textbox(
            label="Loaded Models",
            value="",
            interactive=False,
        )

        with gr.Row():
            with gr.Column(scale=1, min_width=100):
                new_chat_button = gr.Button(
                    "New chat",
                    variant="primary",
                    size="md",
                    # icon=utils.get_icon_path("plus.svg"),
                    # scale=0,
                )
                chat_history_dataset = gr.Dataset(
                    components=[gr.Textbox(visible=False)],
                    show_label=False,
                    layout="table",
                    type="index",
                )
            with gr.Column(scale=6):
                chatbot = gr.Chatbot(
                    reasoning_tags=[("<think>", "</think>")],
                    )

                with gr.Row():
                    role_choice = gr.Dropdown(
                        label="Role",
                        choices=["user", "system", "developer"],
                        value="user",
                        scale=1
                    )

                    chat_input = gr.MultimodalTextbox(
                        interactive=True,
                        submit_btn=True,
                        stop_btn=True,
                        placeholder="Ask anything...",
                        scale=5
                    )
            with gr.Column(scale=1, min_width=100):
                gr.Markdown("### Tools")

                enabled_tools = gr.CheckboxGroup(
                    label="Enabled Tools",
                    choices=[(tool_schema["name"], json.dumps(tool_schema)) for tool_schema in tool_registry.get_tool_schemas()],
                    interactive=True,
                )

                tool_choice = gr.Radio(
                    label="Tool Choice",
                    choices=["auto", "required", "none"],
                    value="auto",
                    interactive=True,
                )

            model_select.change(
                load_model,
                inputs=[session_state, model_select, retain_checkbox],
                outputs=[loaded_models_list]
            ).then(
                lambda: "",
                inputs=None,
                outputs=[chat_input],
                queue=False
            ).then(
                toggle_tool_support,
                inputs=None,
                outputs=[enabled_tools, tool_choice],
                queue=False
            )

            submit_event = chat_input.submit(
                store_user_input_and_clear,
                inputs=[session_state, chat_input],
                outputs=[chat_input, session_state],
                queue=True,
            ).then(
                enable_new_request_flag,
                inputs=[session_state],
                outputs=None,
                queue=True,
            ).then(
                get_model_response,
                inputs=[session_state, chatbot, enabled_tools, role_choice],
                outputs=[chatbot],
                queue=True,
            ).then(
                update_current_conversation,
                inputs=[chatbot],
                outputs=None,
                queue=True,
            ).then(
                update_conversation_history,
                inputs = None,
                outputs = [chat_history_dataset],
                queue=True,
            )

            chat_input.stop(
                stop_generation,
                inputs=None,
                outputs=None,
                cancels=[submit_event],
                queue=False
            )

            new_chat_button.click(
                list,
                inputs = None,
                outputs = [chatbot],
                queue=True,
            ).then(
                load_new_conversation,
                inputs = [session_state],
                outputs = [chatbot],
                queue=True,
            ).then(
                update_conversation_history,
                inputs = None,
                outputs = [chat_history_dataset],
                queue=True,
            )

            chat_history_dataset.click(
                lambda: "",
                inputs=None,
                outputs=[chat_input],
                queue=True,
            ).then(
                list,
                inputs = None,
                outputs = [chatbot],
                queue=True,
            ).then(
                load_previous_conversation,
                [session_state, chat_history_dataset],
                [chatbot],
                queue=True,
                show_progress="hidden",
            )

            tool_choice.change(
                update_tool_choice,
                inputs=[tool_choice],
                outputs=None,
                queue=True,
            )

            enabled_tools.change(
                update_available_tools,
                inputs=[enabled_tools],
                outputs=None,
                queue=True,
            )

        full_interface.load(
            initialize_runtime,
            inputs=None,
            outputs=None,
            queue=True,
        ).then(
            load_model,
            inputs=[session_state, model_select, retain_checkbox],
            outputs=[loaded_models_list],
            queue=True,
        ).then(
            toggle_tool_support,
            inputs=None,
            outputs=[enabled_tools, tool_choice],
            queue=False
        ).then(
            update_conversation_history,
            inputs=None,
            outputs=[chat_history_dataset],
            queue=False,
        ).then(
            load_new_conversation,
            inputs=[session_state],
            outputs=[chatbot],
            queue=False,
        )

        full_interface.unload(
            cleanup_runtime,
        )

    full_interface.launch(pwa=True, server_name="0.0.0.0", server_port=7860)

if __name__ == "__main__":
    main()