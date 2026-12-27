from token import OP
from typing import List, Optional, Annotated
from langgraph.graph.message import add_messages
from pydantic import BaseModel, Field
import operator


class Evidence(BaseModel):
# Generate Code
    parallel_chain_id:str
    task:str
    generated_code: Optional[str] = None

# Security Issues
    security_issues:bool = True
    feedback:Optional[str] = None
    no_of_tries_security:int = 0

# Run Code
    stdout_or_stderr : Optional[str] = None
    successful_execution:bool = False
    no_of_tries_unsuccessful:int = 0
    feedback_of_code:Optional[str] = None

# Output To LLM
    code_summary: Optional[str] = None
    result_summary: Optional[str] = None
    to_include_result:bool = True

class WebSearch(BaseModel):
    parallel_search_id:str
    query:str
    result:Optional[str] = None

class State(BaseModel):
#Intake
    user_message:Optional[str] = None
    exact_problem:Optional[str] = None
    additional_info:Optional[str] = None
    wants_solved_automatically:bool = True
    phase: str = "Not_Started"
    os_name:str = "Windows"

#Conversational
    conversation_history: Annotated[List, add_messages] = Field(default_factory=list)
     
#Web Search
    search_query: List[str] = Field(default_factory=list)
    search_results:Optional[List[str]] = Field(default_factory=list)

# Evidence Collection
    evidence_required: List[str] = Field(default_factory=list)

# Hypothesis Information Requester
    latest_hypothesis:Optional[str] = None
    #questions_to_user:List[dict] = Field(default_factory=list)
    #is_restarting_allowed:bool = True


# Hypothesis Generation
    hypothesis_phase:str = "Initial"
    #answers_by_user:List[str] = Field(default_factory=list)
    collected_evidences: Annotated[List[Evidence], operator.add] = Field(default_factory=list)
    web_search_results: Annotated[List[WebSearch], operator.add] = Field(default_factory=list)
    solutions_generated: Annotated[List[str | list[str]],operator.add] = Field(default_factory=list)
    solution:Optional[str] = None

# DIY Solution
    diy_generator:Optional[str] = None

# Script Generation
    gen_script:List[str] = Field(default_factory=list)
    ps_code:Optional[str] = None
    #steps_to_user:Optional[str]
    #is_restart_required:bool

# Security Auditor
    security_passed:bool = False
    feedback_if_failed: Optional[str] = None
    no_of_tries_4_security_script:int = 0
    no_of_tries_4_security_solution:int = 0
    to_solution_node_if_failed:bool = False
    #to_user:Optional[str] = None

# Rollback Information Collector
    rollback_feasible:Optional[bool] = None
    rollback_get_info_code:Optional[str] = True

# Rollback Information Collector Security Auditor
    rollback_info_collector_feedback:Optional[str] = None
    rollback_info_security_failed:bool = False
    no_of_security_retries_roolback_info: int = 0
    
# Rollback Information Collection Result
    info_col_successful:Optional[bool] = None
    info_col_output:Optional[str] = None
    info_col_code_run_feedback:Optional[str] = None
    no_of_output_retries_roolback_info: int = 0

# Rollback Not Possible Human Approval
    approved_by_user_to_proceed_wo_rollback:bool = False

# Run Solution Code & Output Parser
    code_executed:bool = False
    code_output:Optional[str] = None
    code_worked_correctly:Optional[bool] = None
    feedback_if_error:Optional[str] = None
    no_of_code_writing_tries:int = 0

# Verification Node
    can_verify_using_code:bool = True
    code_for_verif:Optional[str] = None
    instructions_for_manual_verif:Optional[str] = None

# Verification Code Security
    verif_code_security_passed:bool = False
    feedback_4_verif_code_security:Optional[str] = None
    no_of_security_retries_verif_code:int = 0

# Verification Human Approval
    approved_by_user:bool = False
    feedback_by_user:Optional[str] = None

# Verification Code Run
    verif_code_output:str 
    verif_code_worked_correctly:bool = False
    feedback_4_verif_code:Optional[str]
    no_of_retries_verif_code:int = 0
    problem_solved:Optional[bool] = None
    

# Rollback Code
    rollback_feasible_after_execution:Optional[bool] = None
    rollback_code:Optional[str] = None

# Rollback Security Auditor
    will_it_restore:bool = False
    feedback_if_not:Optional[str] = None
    no_of_rollback_security_tries: int = 0


# Rollback Human Approval 
    rollback_user_approval:bool = False
    
# Rollback Code Run
    rollback_code_ran_without_error:bool = False
    feedback_4_rollback_code:Optional[str] = None
    no_of_rollback_code_retries:int = 0
    rollback_codes_ran:Annotated[list[tuple[str,str,str]],operator.add] = Field(default_factory=list)

# Feedbacks
    solution_combined_feedbacks:Annotated[List[str],operator.add] = Field(default_factory=list)
    code_run_combined_feedbacks:Annotated[List[str],operator.add] = Field(default_factory=list)
    code_security_combined_feedbacks:Annotated[List[str],operator.add] = Field(default_factory=list)