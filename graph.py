from re import sub
from langgraph.types import Send
from langgraph.graph import StateGraph, START, END
from state import State, Evidence, WebSearch
import nodes
from langchain_core.runnables import RunnableConfig

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

checkpointer = InMemorySaver()
store = InMemoryStore()




sub_workflow = StateGraph(Evidence)

# Router Functions

def evidence_security_routing(state:Evidence):
    if (state.no_of_tries_security > 0) and (state.security_issues == True):
        return "generate_evidence_code"
    else:
        return "run_evidence_code"

def evidence_run_conditional(state:Evidence):
    if(state.no_of_tries_unsuccessful > 0) and (state.successful_execution == False):
        return "generate_evidence_code"
    else:
        return "evidence_output_to_llm"

def max_passes_done(state:Evidence):
    if(state.no_of_tries_unsuccessful > 2) and (state.no_of_tries_security > 2):
        return "max_retries_reached"
    else:
        return "security_issues_evidence_code"

def transfer_evidence_to_state(state:Evidence):
    final = compiled_evidence_graph.invoke(state)
    evidence_obj = Evidence(**final) if isinstance(final, dict) else final
    return {"collected_evidences": [evidence_obj]}

def initator_routing(state:State):
    if not state.evidence_required and not state.search_query:
        return "hypothesis_generation"
    else:
        return "init_to_web_evid"

def web_evid_routing(state:State):
    if not state.hypothesis_phase or state.hypothesis_phase == "searching_hypothesis" or state.hypothesis_phase == "info_collected":
        return "hypothesis_generation"
    elif state.hypothesis_phase == "web_searching_solution":
        return "solution_generation"

def hypothesis_routing(state:State):
    if state.hypothesis_phase == "found":
        return "solution_generation"
    elif state.hypothesis_phase == "generated":
        return "hypothesis_info_requester"
    elif state.hypothesis_phase == "searching_hypothesis":
        return "init_to_web_evid"
#    elif state.hypothesis_phase == "generic":
#        return "conversational"

def solution_routing(state:State):
    if state.hypothesis_phase == "web_searching_solution":
        return "init_to_web_evid"
    elif state.hypothesis_phase == "solutions_exhausted":
        return "hypothesis_generation"
    elif state.hypothesis_phase == "solution_generated":
        if state.wants_solved_automatically:
            return "script_generation"
        else:
            return "diy_generator"

def script_gen_routing(state:State):
    if state.hypothesis_phase == "To_solution_node":
        return "solution_generation"
    else:
        return "script_completion"

def security_routing(state:State):
    if state.security_passed:
        return "rollback_info_collector"
    elif state.to_solution_node_if_failed:
        return "solution_generation"
    else:
        return "script_generation"

def rollback_info_routing(state:State):
    if state.rollback_feasible:
        return "rollback_info_collector_security"
    #elif not state.rollback_feasible:
    #    return "conversational"

def rollback_info_security_routing(state:State):
    if state.rollback_info_security_failed:
        return "rollback_info_collector"
    elif not state.rollback_info_security_failed:
        return "rollback_info_collector_runner"

def rollback_info_runner_routing(state:State):
    if state.info_col_successful:
        return "script_runner"
    elif not state.info_col_successful:
        return "rollback_info_collector"

def code_output_routing(state:State):
    if not state.code_worked_correctly:
        return "script_generation"
    elif state.can_verify_using_code:
        return "verification_code_gen"
    elif not state.can_verify_using_code:
        return "manual_verification_instructions"

def verif_code_gen_routing(state:State):
    if not state.can_verify_using_code:
        return "manual_verification_instructions"
    else:
        return "verification_code_security"

def verif_code_security_routing(state:State):
    if not state.verif_code_security_passed:
        return "verification_code_gen"
    elif state.verif_code_security_passed:
        return "verification_output"

def verification_output_routing(state:State):
    if not state.verif_code_worked_correctly:
        return "verification_code_gen"
    elif not state.problem_solved:
        return "solution_generation"
    elif state.problem_solved:
        return "verification_human_approval"

def rollback_code_gen_routing(state:State):
    if not state.rollback_feasible_after_execution:
        return "conversational"
    elif state.rollback_feasible_after_execution:
        return "rollback_security_auditor"

def rollback_security_routing(state:State):
    if not state.will_it_restore:
        return "rollback_code_generation"
    elif state.will_it_restore:
        return "rollback_human_approval"

def rollback_code_run_routing(state:State):
    if not state.rollback_code_ran_without_error:
        return "rollback_code_generation"
    elif state.rollback_code_ran_without_error:
        return "manual_rollback_instructions"
    






workflow = StateGraph(State)
workflow.add_node("intake", nodes.intake)
workflow.add_node("initiator",nodes.initiator)
workflow.add_node("init_to_web_evid",nodes.init_to_web_evid)
workflow.add_node("transfer_evidence_to_state",transfer_evidence_to_state)
workflow.add_node("conversational",nodes.conversational)
workflow.add_node("web_search",nodes.web_search)
sub_workflow.add_node("generate_evidence_code",nodes.generate_evidence_code)
sub_workflow.add_node("security_issues_evidence_code",nodes.security_issues_evidence_code)
sub_workflow.add_node("run_evidence_code",nodes.run_evidence_code)
sub_workflow.add_node("evidence_output_to_llm",nodes.evidence_output_to_llm)
workflow.add_node("hypothesis_generation",nodes.hypothesis_generation)
workflow.add_node("hypothesis_info_requester",nodes.hypothesis_info_requester)
workflow.add_node("solution_generation",nodes.solution_generation)
workflow.add_node("diy_generator",nodes.diy_generator)
workflow.add_node("script_generation",nodes.script_generation)
workflow.add_node("script_completion",nodes.script_completion)
workflow.add_node("security_auditor",nodes.security_auditor)
workflow.add_node("rollback_info_collector",nodes.rollback_info_collector)
workflow.add_node("rollback_infeasible_human_approval",nodes.rollback_infeasible_human_approval)
workflow.add_node("rollback_info_collector_security",nodes.rollback_info_collector_security)
workflow.add_node("rollback_info_collector_runner",nodes.rollback_info_collector_runner)
workflow.add_node("script_runner",nodes.script_runner)
workflow.add_node("code_output",nodes.code_output)
workflow.add_node("verification_code_gen",nodes.verification_code_gen)
workflow.add_node("manual_verification_instructions",nodes.manual_verification_instructions)
workflow.add_node("verification_code_security",nodes.verification_code_security)
workflow.add_node("verification_output",nodes.verification_output)
workflow.add_node("verification_human_approval",nodes.verification_human_approval)
workflow.add_node("rollback_code_generation",nodes.rollback_code_generation)
workflow.add_node("rollback_security_auditor",nodes.rollback_security_auditor)
workflow.add_node("rollback_human_approval",nodes.rollback_human_approval)
workflow.add_node("rollback_code_run",nodes.rollback_code_run)
workflow.add_node("manual_rollback_instructions",nodes.manual_rollback_instructions)

# Edge
sub_workflow.add_edge(START, "generate_evidence_code")
sub_workflow.add_conditional_edges("generate_evidence_code",max_passes_done,{
    "security_issues_evidence_code":"security_issues_evidence_code",
    "max_retries_reached":END
    })
sub_workflow.add_conditional_edges("security_issues_evidence_code",evidence_security_routing,{
    "generate_evidence_code":"generate_evidence_code",
    "run_evidence_code":"run_evidence_code"
})
sub_workflow.add_conditional_edges("run_evidence_code",evidence_run_conditional,{
    "generate_evidence_code":"generate_evidence_code",
    "evidence_output_to_llm":"evidence_output_to_llm"
})
sub_workflow.add_edge("evidence_output_to_llm",END)

compiled_evidence_graph = sub_workflow.compile()

"""
What happens after:
Conversational
diy_generator
generate_evidence_code limits exhausted
hypothesis_generation limits exhausted
rollback_feasible is false
manual_verification_instructions are generated
verification_human_approval
manual_rollback_instructions
rollback_human_approval
after rollback completed
"""

workflow.add_edge(START,"intake")
workflow.add_edge("intake","initator")
workflow.add_conditional_edges("initator",initator_routing,{
    "init_to_web_evid":"init_to_web_evid",
    "hypothesis_generation":"hypothesis_generation"
})
workflow.add_conditional_edges("web_search",web_evid_routing,{
    "hypothesis_generation":"hypothesis_generation",
    "solution_generation":"solution_generation"
})
workflow.add_conditional_edges("transfer_evidence_to_state",web_evid_routing,{
    "hypothesis_generation":"hypothesis_generation",
    "solution_generation":"solution_generation"
})
workflow.add_conditional_edges("hypothesis_generation",hypothesis_routing,{
    "solution_generation":"solution_generation",
    "hypothesis_info_requester":"hypothesis_info_requester",
    "init_to_web_evid":"init_to_web_evid",
    "conversational":"conversational"
})
workflow.add_edge("hypothesis_info_requester","init_to_web_evid")
workflow.add_conditional_edges("solution_generation",solution_routing,{
    "solution_generation":"solution_generation",
    "script_generation":"script_generation",
    "diy_generator":"diy_generator",
    "hypothesis_generation":"hypothesis_generation",
    "init_to_web_evid":"init_to_web_evid"
})
workflow.add_edge("diy_generator","conversational")
workflow.add_conditional_edges("script_generation",script_gen_routing,{
    "script_completion":"script_completion",
    "solution_generation":"solution_generation"
})
workflow.add_edge("script_completion","security_auditor")
workflow.add_conditional_edges("security_auditor",security_routing,{
    "solution_generation":"solution_generation",
    "script_generation":"script_generation",
    "rollback_info_collector":"rollback_info_collector"
})
workflow.add_conditional_edges("rollback_info_collector",rollback_info_routing,{
    "rollback_info_collector_security":"rollback_info_collector_security",
    "conversational":"conversational"
})
workflow.add_conditional_edges("rollback_info_collector_security",rollback_info_security_routing,{
    "rollback_info_collector_runner":"rollback_info_collector_runner",
    "rollback_info_collector":"rollback_info_collector"
})
workflow.add_conditional_edges("rollback_info_collector_runner",rollback_info_runner_routing,{
    "rollback_info_collector":"rollback_info_collector",
    "script_runner":"script_runner"
})
workflow.add_edge("script_runner","code_output")
workflow.add_conditional_edges("code_output",code_output_routing,{
    "manual_verification_instructions":"manual_verification_instructions",
    "verification_code_gen":"verification_code_gen",
    "script_generation":"script_generation"
})
workflow.add_conditional_edges("verification_code_gen",verif_code_gen_routing,{
    "manual_verification_instructions":"manual_verification_instructions",
    "verification_code_security":"verification_code_security"
})
workflow.add_conditional_edges("verification_code_security",verif_code_security_routing,{
    "verif_code_gen_routing":"verif_code_gen_routing",
    "verification_output":"verification_output"
})
workflow.add_conditional_edges("verification_output",verification_output_routing,{
    "verification_code_gen":"verification_code_gen",
    "solution_generation":"solution_generation",
    "verification_human_approval":"verification_human_approval"
})
workflow.add_conditional_edges("rollback_code_generation",rollback_code_gen_routing,{
    "conversational":"conversational",
    "rollback_security_auditor":"rollback_security_auditor"
})
workflow.add_conditional_edges("rollback_security_auditor",rollback_security_routing,{
    "rollback_code_generation":"rollback_code_generation",
    "rollback_human_approval":"rollback_human_approval"
})
workflow.add_conditional_edges("rollback_code_run",rollback_code_run_routing,{
    "rollback_code_generation":"rollback_code_generation",
    "manual_rollback_instructions":"manual_rollback_instructions"
})




config: RunnableConfig

stop_requested = False

compiled = workflow.compile(checkpointer=checkpointer, store=store)
for chunk in compiled.stream(input, config, stream_mode="updates"):
    if stop_requested:
        break

print(compiled.get_graph().draw_mermaid())