from fos_rag.interface_model import InterfaceChatOpenAI as ChatOpenAI
from fos_rag.ai_clock import with_runtime_clock
from fos_rag.isolated_model_worker import merge_system_messages


class ClockedChatOpenAI(ChatOpenAI):
    """Refresh time for sync/async, streamed and non-streamed OpenAI-compatible calls."""
    clock_in_record_state: bool = False

    def _get_request_payload(self,input_,*,stop=None,**kwargs):
        payload=super()._get_request_payload(input_,stop=stop,**kwargs)
        if 'messages' in payload:
            role='developer' if any(message.get('role')=='developer' for message in payload['messages']) else 'system'
            # Tracker conversations already carry a fresh server clock in each turn's trailing state.
            # A second timestamp in the leading system message would invalidate their cached prefix.
            payload['messages']=(merge_system_messages(payload['messages']) if self.clock_in_record_state
                                 else with_runtime_clock(payload['messages'],role=role))
        return payload
