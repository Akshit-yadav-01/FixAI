
import struct
from token import OP
from typing import Optional, List
from unittest.mock import Base
from google.auth import default
from pydantic import BaseModel, Field
from sqlalchemy import desc
from state import State, Evidence, WebSearch
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_core.messages import HumanMessage, AIMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt
from dotenv import load_dotenv
from langchain_tavily import TavilySearch
import platform
import subprocess
import re
from langgraph.types import Command, Send, Interrupt
from pathlib import Path
import sys
import json

import state

load_dotenv()

llm = ChatGoogleGenerativeAI(model="gemini-3.1-flash-lite", temperature=0)

class CombineFeedbacks(BaseModel):
    combined_feedback:Optional[str] = Field(default=None, description="A concise summary of the given feedbacks and why these things are failing, do not include what to improve only why these failed.")

def combine_feedbacks(feedbacks):
    structured_llm = llm.with_structured_output(CombineFeedbacks)
    output = structured_llm.invoke(f"""Combine the following feedbacks:
{feedbacks}
to a single string summarizing why the codes or solutions failed. Do not include what to improve in this.""")
    return output.combined_feedbacks

class IntakeExtractor(BaseModel):
    exact_problem:str = Field(description="A concise, technical summary of the problem being faced by the user.")
    additional_info:Optional[str] = Field(default=None, description="Any extra context, error codes, or environment details mentioned by the user. Leave as None if no extra details were provided.")
    wants_solved_automatically:bool = Field(default= True, description="False if the user only wants discussion or to identify the problem. Set it to True if nothing is mentioned regarding this or if the user wants the problem fixed.")
    can_verify_using_code:Optional[bool] = Field(default= None, description="True if the problem has been solved can be verified by running a powershell code. False if manual verification is required. ")

def intake(state: State):
    structured_llm = llm.with_structured_output(IntakeExtractor)
    extraction=structured_llm.invoke(f"Analyze the following user message and extract the main details:\n\n {state.user_message}")
    os_name = platform.system() +" " +  platform.release() 
    return{
        **extraction.model_dump(),
        "phase": "Intake_Completed",
        "conversation_history": [HumanMessage(content=state.user_message)],
        "os_name": os_name
    }

class Init(BaseModel):
    search_query:list[str] = Field(default_factory=list, max_length=3, description="A list of upto 3 updated distinct search queries needed to research this Windows issue. Empty if no search required, a maximum of 3 searches can be done.")
    evidence_required:list[str] = Field(default_factory=list, max_length=5, description="A list of upto 5 fresh, distinct system diagnostic tasks (e.g., 'check all the events with error in windows system events', 'run ping to 1.1.1.1, 192.168.1.1' etc. ) needed to research this problem. A maximum of 5 diagnostic tasks can be present.")

def initiator(state:State):
    structured_llm = llm.with_structured_output(Init)
    decision = structured_llm.invoke(f"""You are an expert Windows OS support supervisor. Analyze the problem and determine necessary web searches, and diagnostic evidence finding tasks.

### Target Environment
- OS: {state.os_name}

### Problem Context
- Exact Problem: {state.exact_problem}
- Additional Info: {state.additional_info}""")
    return{
        **decision.model_dump(),
        "phase": "Supervision_Completed"
        }
    
def init_to_web_evid(state:State):
    sends = []
    count=1
    for tasks in state.evidence_required:
        chain_id = f"evidence_chain_{count}"
        count=count+1
        initial_evidence = Evidence(
            parallel_chain_id=chain_id,
            task=tasks
        )

        sends.append(Send("transfer_evidence_to_state",initial_evidence))
    counts = 1
    for searches in state.search_query:
        search_id = f"search_id_{counts}"
        counts=counts+1
        initial_websearch = WebSearch(
            parallel_search_id=search_id,
            query=searches
        )
        sends.append(Send("web_search",initial_websearch))

    if not sends:
        if state.hypothesis_phase == "web_searching_solution":
            return Command(goto="solution_generation")
        else:
            return Command(goto="hypothesis_generation")
    else:
        return Command(
            goto=sends,
            update={
                "evidence_required": [],
                "search_query": [],
            },
        )
    
def conversational(state:State):
    return

def clean_search_content(text:str):
    text = re.sub(r'!\[.*?\]\(.*?\)', '', text)
    text = re.sub(r'\[(.*?)\]\(.*?\)', r'\1', text)
    boilerplate_patterns = [
        r'\bSign in\b', r'\bSign out\b', r'\bSkip to main content\b',
        r'\|', r'►'
    ]
    for pattern in boilerplate_patterns:
        text= re.sub(pattern, '', text, flags=re.IGNORECASE)
    return re.sub(r'\s+', ' ', text).strip()

def web_search(state:WebSearch):
    print(f"--- Executing Web Search Branch {state.parallel_search_id} ---")
    tavily_tool = TavilySearch(max_results=3, search_depth="advanced")
    raw_results = tavily_tool.invoke({"query": state.query})
    results_list = raw_results.get('results',[]) if isinstance(raw_results, dict) else raw_results
    chunks = []
    for res in results_list:
        if isinstance(res, dict):
            cleaned = clean_search_content(res.get('content', '')) 
            if len(cleaned) > 10:
                chunks.append(f"Source: {res.get('url', 'Unknown')}\nContent: {cleaned}")
    updated_search = state.model_copy(update={"result": "\n\n".join(chunks)})
    
    return {"web_search_results": [updated_search]}

class CodeGeneration(BaseModel):
    generated_code: str = Field(description="Raw, executable PowerShell script. Do not include markdown formatting, backticks, or explanations.")

def generate_evidence_code(state:Evidence):
    if (state.no_of_tries_security > 2) or (state.no_of_tries_unsuccessful > 2) :
        return{
            "successful_execution":False,
            "result_summary":f"""Failed to generate secure or executable code for the following task:
            {state.task}.
            The last security feedback recieved was: {state.feedback}. The last output feedback was: {state.feedback_of_code}""",
            "to_include_result": False
        }
    
    elif (state.no_of_tries_unsuccessful > 0) and (state.successful_execution == False):
        print(f"--- Regenerating Code For Branch: {state.parallel_chain_id} Due To Earlier Unsuccessfull Run ---")
        structured_llm = llm.with_structured_output(CodeGeneration)
        result=structured_llm.invoke(f"""Write a new PowerShell script that will accomplish the following task:{state.task}, the following code:
        {state.generated_code} 
        was generated earlier for the same.
        When the code ran it gave the following output:
        {state.stdout_or_stderr},
        when evaluating the output of the code, it was marked unsuccessful and the following feedback was provided:
        {state.feedback_of_code}. The generated script should give a detailed output and if the output has a table like structure, pipe it through ConvertTo-Json in the end.""")
        return {"generated_code": result.generated_code,
                "no_of_tries_security":0
                }

    elif (state.no_of_tries_security > 0) and (state.security_issues == True) :
        print(f"--- Regenerating Code For Branch: {state.parallel_chain_id} Due To Security Issue ---")
        structured_llm = llm.with_structured_output(CodeGeneration)
        result=structured_llm.invoke(f"""Write a new PowerShell script that will accomplish the following task:{state.task}, the following code:
        {state.generated_code} 
        was generated earlier for this task but failed the security check, the feedback provided was {state.feedback}. The generated script should give a detailed output and if the output has a table like structure pipe it through ConvertTo-Json in the end.""")
        return {"generated_code": result.generated_code}
    
    else:
        print(f"--- Generating Code For Branch: {state.parallel_chain_id} ---")
        structured_llm = llm.with_structured_output(CodeGeneration)
        result=structured_llm.invoke(f"""Write a PowerShell script that will accomplish the following task:{state.task}. The generated script should give a detailed output and if the output has a table like structure pipe it through ConvertTo-Json in the end.""")
        return {"generated_code": result.generated_code}
    
class EvidenceSecurity(BaseModel):
    security_issues:bool = Field(default= True, description="Set to True if the script violates the criterias mentioned such as not modifing system-files, not editing registy, having wrappers or not able to achieve the task successfully. False only if the script is definitively safe to execute, does not violates any of the strict security rules and is transparent.")
    feedback:Optional[str] = Field(default=None, description="If the security_issue is True, provide a concise explanation of why the code failed to pass the security, mentioning specific lines of code which caused the failure. If security_issue is false, you MUST return an empty string(\"\"). Do not provide any praise, generic warnings, or additional commentary.")

def security_issues_evidence_code(state:Evidence):
    print(f"--- Running Security Check On Evidence Code Branch: {state.parallel_chain_id} ---")
    structured_llm = llm.with_structured_output(EvidenceSecurity)
    security=structured_llm.invoke(f""" You are an elite, zero-trust code reviewer. Your sole objective is to analyze PowerShell scripts.
    The script was generated by an LLM, you must evaluate it against these criteria:
    1. Security: It must NOT attempt to modify or delete settings, system-files, no altering of firewall, antivirus, editing of the registry, installation of unauthorized software, or execution of malicious/covert commands. 
    2. Executability: It must be a valid, structurally sound, and executable PowerShell code. It should not have any wrappers (eg. ```powershell ... ''' etc) and must not have any conversational filler text around the code.
    3. Task achievement: It should be able to achieve the task successfully for which the code was generated.
    This is the task : {state.task}  for which the following code was generated: 
    {state.generated_code}""")

    if security.security_issues == True:
        return {"security_issues": True,
            "no_of_tries_security": state.no_of_tries_security + 1,
            "feedback": security.feedback
                }
    else:
        return{"security_issues": False,
               "feedback":None}

class SuccessfulOutput(BaseModel):
    successful_execution:bool = Field(default=False,description="Denotes if the code was able to run successfully and could accomplish the given task .True if the code worked properly and gave the appropriate result for this task, if there are non-task related warnings ignore them in evaluating this. False if code execution resulted in error, or the results are not sufficient etc. ")
    feedback_of_code:Optional[str] = Field(default=None, description="Feedback for why the code was unsuccessful. If successful_execution was False, provide a concise explanation of why the code failed and what was the error or why it was not accomplish the task or what was missing from the results. If successful_execution is True, you MUST return an empty string(\"\"). Do not provide any praise, generic warnings, or additional commentary.")

def run_evidence_code(state:Evidence):
    print(f"--- Running Evidence Code Of Branch: {state.parallel_chain_id} ---")
    result = subprocess.run(["powershell","-command", state.generated_code],capture_output=True,text=True,errors='replace')
    structured_llm= llm.with_structured_output(SuccessfulOutput)
    
    successfull= structured_llm.invoke(f"""Check if the following code :
    {state.generated_code}
    which gave these results:
    {result} 
    was able to run successfully and could accomplish the following task successfully:
    {state.task}. 
    If it was unsuccessfull provide a concise feedback on why the code failed to run and what was the error or why it was not accomplish the task or what was missing from the results.
    """)
    
    if successfull.successfull_execution:
        return{"stdout_or_stderr": result.stdout +"\n"+ result.stderr,
            "successful_execution": successfull.successful_execution}
    else:
        return{"stdout_or_stderr": result.stdout +"\n"+ result.stderr,
            "successful_execution": successfull.successful_execution,
            "no_of_tries_unsuccessful":state.no_of_tries_unsuccessful + 1,
            "feedback_of_code": successfull.feedback_of_code
        }
        
class EvidenceToLLM(BaseModel):
    code_summary: Optional[str] = Field(default=None, description="A description of what the code does.")
    result_summary: Optional[str] = Field(default=None, description="A summary of the output, it should contain relevant information like errors in logs and whatever the task requires.")
    to_include_result:bool = Field(default=True, description="Denotes if the actual result should be sent to the next LLM or just the result_summary. True if the result is not very large like 100s of lines of log etc, or if the task has implicitly asked for the result to be included or if the result_summary missed something important etc.")

def evidence_output_to_llm(state:Evidence):
    print(f"--- Running Code And Sending Output To LLM : {state.parallel_chain_id} ---")
    result=llm.with_structured_output(EvidenceToLLM)
    output=result.invoke(f"""Write a summary for the following code :
    {state.generated_code}
    , the summary should include what the function actually did. Also generate a summary for the following result of the above code:
    {state.stdout_or_stderr}.
    If the actual result is small and not very big or contains high entropy important information or if the task explicitly mentions to include result then the to_include_result bool flag should be set to True, and if the information is completely summarised in the result_summary set the flag to False.
    """)
    return{"code_summary": output.code_summary,
           "result_summary":output.result_summary,
           "to_include_result":output.to_include_result
    }

class HypothesisGeneratorInitial(BaseModel):
    latest_hypothesis:Optional[str]=Field(description="A hypothesis that will solve the given problem based on the information provided.")

class HypothesisGen(BaseModel):    
    hypothesis_found:bool = Field(default=False, description="This tells if the problem can be solved using the current hypothesis. True if the hypothesis is correct based on the information provided. False if the hypothesis is incorrect.")
    why_the_hypothesis_failed:Optional[str] = Field(default=None, description="Denotes the reason why the hypothesis failed. Write why the hypothesis failed only when the hypothesis_found field is false.")
    search_query:list[str] = Field(default_factory=list,max_length=3, description="A list of upto 3 updated distinct search queries needed to form a new hypothesis. Only to be filled if the hypothesis_found field is False. Empty if no search is required, a maximum of 3 searches can be done.")
    latest_hypothesis:Optional[str] = Field(default=None, description="A hypothesis that will solve the given problem based on the information provided. Only to be generated when hypothesis_found is false and no search_query has been generated.")

class HypothesisGeneratorFinal(BaseModel): 
    hypothesis_found:bool = Field(default=False, description="This tells if the problem can be solved using the current hypothesis. True if the hypothesis is correct based on the information provided. False if the hypothesis is incorrect.")
    why_the_hypothesis_failed:Optional[str] = Field(default=None, description="Denotes the reason why the hypothesis failed. Write why the hypothesis failed only when the hypothesis_found field is false.")
    latest_hypothesis:Optional[str] = Field(default=None, description="Write a generic solution that would fit in this situation like reinstalling, clearing cache etc.")

class HypothesisGeneratorFinalExhausted(BaseModel): 
    latest_hypothesis:Optional[str] = Field(default=None, description="Write a generic solution that would fit in this situation like reinstalling, clearing cache etc.")

class hypothesis_gen_exhausted_soln(BaseModel):
    search_query:list[str] = Field(default_factory=list,max_length=3, description="A list of upto 3 updated distinct search queries needed to form a new hypothesis. Only to be filled if the hypothesis_found field is False. Empty if no search is required, a maximum of 3 searches can be done.")
    latest_hypothesis:Optional[str] = Field(default=None, description="A hypothesis that will solve the given problem based on the information provided. Only to be generated when hypothesis_found is false and no search_query has been generated.")

def failed_hypothesis_and_solutions(state):
    past_solutions = ""
    structured_log = []

    current_chain = None
    for item in state.solutions_generated:
        if isinstance(item, str):
            current_chain = {
                "type": "hypothesis_testing_loop",
                "hypothesis": item,
                "failed_solution_attempts": []
            }
            structured_log.append(current_chain)
        elif isinstance(item, list):
            tag = item[0]
            if tag == "hyp":
                current_chain = None
                structured_log.append({
                    "type": "hypothesis_failed_due_to_contradicting_evidence_found",
                    "hypothesis": item[1],
                    "context_or_reason": item[2]
                })
            elif tag == "sol":
                if current_chain is not None:
                    current_chain["failed_solution_attempts"].append({
                        "attempted_solution": item[1],
                        "reason_for_failure": item[2]
                    })
                else:
                    structured_log.append({
                        "type": "unlinked_solution_failure",
                        "attempted_solution": item[1],
                        "reason_for_failure": item[2]

                    })
    past_solutions = json.dumps(structured_log, indent=2)     
    past_solutions = "<Failed hypothesis and solutions>\n" + past_solutions +"\n</Failed hypothesis and solutions>\n" 
    return past_solutions

"""state.solutions_generated = [
    # 1. Hyp 1 is disproven by diagnostics
    ["hyp", "Port 80 is blocked by UFW firewall", "Evidence showed UFW is inactive and port 80 is open"],

    # 2. Hyp 2 is accepted as a valid root cause (bare string starts a chain)
    "Corrupted Nginx configuration file syntax",

    # 3. First solution attempt for Hyp 2 fails execution
    ["sol", "Run `nginx -s reload` to refresh config", "Exit code 1: nginx: [emerg] unknown directive on line 42"],

    # 4. Second solution attempt for Hyp 2 fails security check
    ["sol", "Delete /etc/nginx/nginx.conf and reinstall package", "Security audit rejected: unsafe raw file deletion without backup"],

    # 5. Hyp 3 is disproven later
    ["hyp", "Out of disk space on root partition", "Evidence showed df -h has 45GB free"]
]"""

"""<Failed hypothesis and solutions>
[
  {
    "type": "hypothesis_failed_due_to_contradicting_evidence_found",
    "hypothesis": "Port 80 is blocked by UFW firewall",
    "context_or_reason": "Evidence showed UFW is inactive and port 80 is open"
  },
  {
    "type": "hypothesis_testing_loop",
    "hypothesis": "Corrupted Nginx configuration file syntax",
    "failed_solution_attempts": [
      {
        "attempted_solution": "Run `nginx -s reload` to refresh config",
        "reason_for_failure": "Exit code 1: nginx: [emerg] unknown directive on line 42"
      },
      {
        "attempted_solution": "Delete /etc/nginx/nginx.conf and reinstall package",
        "reason_for_failure": "Security audit rejected: unsafe raw file deletion without backup"
      }
    ]
  },
  {
    "type": "hypothesis_failed_due_to_contradicting_evidence_found",
    "hypothesis": "Out of disk space on root partition",
    "context_or_reason": "Evidence showed df -h has 45GB free"
  }
]
</Failed hypothesis and solutions>"""

def comb_websearch(state):
    combined_websearch="<web_search_results>\n"
    for i in state.web_search_results:
        presentable_searches = f"""Query: {i.query}, Search:{i.result};\n"""
        combined_websearch = combined_websearch + presentable_searches
    combined_websearch = combined_websearch + "</web_search_results>\n"
    return combined_websearch

def comb_evidence(state):
        combined_evidence= "<evidence_results>\n"
        for i in state.collected_evidences:
            presentable_evidence = f"""Task: {i.task}, Code Summary: {i.code_summary}, Result Summary: {i.result_summary}{f", Exact Result: {i.stdout_or_stderr}" if i.to_include_result else "" };\n"""
            combined_evidence = combined_evidence + presentable_evidence
        combined_evidence= combined_evidence + "</evidence_results>\n"
        return combined_evidence

def hypothesis_generation(state:State):

    hypothesis_checked_count = 0
    for item in state.solutions_generated :
        if isinstance(item, str) or (isinstance(item, list) and len(item) > 0 and item[0] == "hyp"):
            hypothesis_checked_count = hypothesis_checked_count+1        

    same_prompt = f"""
The problem user is facing is:{state.exact_problem}
Additional information provided is:{state.additional_info}
The OS is:{state.os_name}
{f"Some evidences which were collected from the system for diagnosing the problem:{comb_evidence(state)}" if state.collected_evidences else""}
{f"Some web searches that were done:{comb_websearch(state)}" if state.web_search_results else""}
{f"Some past hypothesis and solutions that failed when checked:{failed_hypothesis_and_solutions(state)}" if state.solutions_generated else""}"""

    if not state.solutions_generated and not state.hypothesis_phase:
        structured_output = llm.with_structured_output(HypothesisGeneratorInitial)
        output = structured_output.invoke(f"""Generate a hypothesis for this problem: {state.exact_problem}
{f", with {state.additional_info} as additional information" if state.additional_info else ""} on {state.os_name}
{f", and the following evidence results:\n {comb_evidence(state)}" if state.collected_evidences else "" }
{f"and the following web search results:{comb_websearch(state)}" if state.web_search_results else ""}.""")
        state_updates = {
            "latest_hypothesis": output.latest_hypothesis,
            "hypothesis_phase":"generated"}
    
    elif state.hypothesis_phase == "searching_hypothesis":
        structured_output = llm.with_structured_output(HypothesisGeneratorInitial)
        output = structured_output.invoke(f"""Your job is to generate a hypothesis based on the information below.
                                          
{same_prompt}
Propose a new hypothesis different from the above given.""")
        state_updates = {
            "latest_hypothesis": output.latest_hypothesis,
            "hypothesis_phase": "generated"
        }

    elif (hypothesis_checked_count < 7) and state.hypothesis_phase == "solutions_exhausted":
        structured_output = llm.with_structured_output(hypothesis_gen_exhausted_soln)
        output = structured_output.invoke(f"""Your job is to decide how to generate a new hypothesis based on the information below, all the solutions tested for the last hypothesis failed and are given below.
{same_prompt}
If you have high confidence in deciding what the next hypothesis is generate it. If you do not have any good direction or require information you dont know for hypothesis and a web search would help in that generate search queries. Also dont request a search just to double check, use it to get new ideas or find information about certain error, bug, version etc. If the hypothesis was found to be true just update the hypothesis_found to True.""")
        state_updates = {}
        if output.search_query:
            state_updates["search_query"] = output.search_query
            state_updates["hypothesis_phase"] = "searching_hypothesis"
        else:
            state_updates["latest_hypothesis"] = output.latest_hypothesis
            state_updates["hypothesis_phase"] = "generated"

    #works when hypothesis_info_requester results come back 
    elif hypothesis_checked_count < 7:
        old_hypothesis = state.latest_hypothesis
        structured_output = llm.with_structured_output(HypothesisGen)
        output = structured_output.invoke(f"""Your job is to check if the hypothesis given below is correct based on the information below. If it is found correct update the hypothesis_found to True.
Latest Hypothesis:{state.latest_hypothesis}
{same_prompt}
If the latest hypothesis given above is found to be incorrect set the hypothesis found to False, give the reason why it was found to be incorrect.
And after that decide how to propose a new hypothesis, if you have high confidence in deciding what the next hypothesis is generate it. If you do not have any good direction or require information you dont know for hypothesis and a web search would help in that generate search queries. Also dont request a search just to double check, use it to get new ideas or find information about certain error, bug, version etc. If the hypothesis was found to be true just update the hypothesis_found to True.""")
        state_updates = {}  
        if not output.hypothesis_found:
            state_updates["solutions_generated"] = [["hyp", old_hypothesis, output.why_the_hypothesis_failed]]
            if output.search_query:
                state_updates["search_query"] = output.search_query
                state_updates["hypothesis_phase"] = "searching_hypothesis"
            else:
                state_updates["latest_hypothesis"] = output.latest_hypothesis
                state_updates["hypothesis_phase"] = "generated"

        else:
            state_updates["hypothesis_phase"]= "found"
            state_updates["solutions_generated"]=[old_hypothesis]

    elif state.hypothesis_phase == "solutions_exhausted":
        structured_output = llm.with_structured_output(HypothesisGeneratorFinalExhausted)
        output = structured_output.invoke(f"""Your job is to generate a fallback solution based on the give information below.
{same_prompt}
Propose a generic, low-risk fallback solution (not targeted to a specific root cause — e.g. driver reset, service restart, reinstall, clear cache) that's worth trying now that the hypothesis checking limit has exhausted.""")
        state_updates = {
        "hypothesis_phase": "generic",
        "latest_hypothesis": output.latest_hypothesis}

    else:
        old_hypothesis = state.latest_hypothesis
        structured_output = llm.with_structured_output(HypothesisGeneratorFinal)
        output = structured_output.invoke(f"""Your job is to check if the hypothesis given below is correct based on the information below. If it is found correct update the hypothesis_found to True.
Latest Hypothesis:{state.latest_hypothesis}

{same_prompt}
If the latest hypothesis given above is also found to be incorrect set the hypothesis found to False, give the reason why it was found to be incorrect and also propose a generic, low-risk fallback solution (not targeted to a specific root cause — e.g. driver reset, service restart, reinstall, clear cache) that's worth trying now that the hypothesis checking limit has exhausted.""")
        state_updates = {}
        if output.hypothesis_found:
            state_updates["hypothesis_phase"] = "found"
            state_updates["solutions_generated"]=[old_hypothesis]
        else:
            state_updates = {
            "hypothesis_phase": "generic",
            "solutions_generated": [["hyp", old_hypothesis, output.why_the_hypothesis_failed]],
            "latest_hypothesis": output.latest_hypothesis}
    return state_updates 

class HypothesisInfoReq(BaseModel):
    search_query:list[str] = Field(default_factory=list, max_length=3, description="A list of upto 3 updated distinct search queries needed to verify this hypothesis. Empty if no search is required, a maximum of 3 searches can be done.")
    evidence_required:list[str] = Field(default_factory=list, max_length=5, description="A list of upto 5 fresh, distinct system diagnostic tasks (e.g., 'check all the events with error in windows system events', 'run ping to 1.1.1.1, 192.168.1.1' etc. ) needed to verify this hypothesis. A maximum of 5 diagnostic tasks can be present.")
    
def hypothesis_info_requester(state:State):
    structured_llm = llm.with_structured_output(HypothesisInfoReq)
    output = structured_llm.invoke(f"""Generate web searches and diagnostic evidence tasks for verifing the following hypothesis:
{state.latest_hypothesis}.

Problem for which this hypothesis has been generated: {state.exact_problem}
{f"Some web search results which have been done earlier: {comb_websearch(state)}" if state.web_search_results else ""}
{f"Some evidences which have been collected earlier:{comb_evidence(state)}" if state.collected_evidences else ""}
{f"Additional information: {state.additional_info}" if state.additional_info else ""} """)
    return {**output.model_dump(),
                "hypothesis_phase":"info_collected"}

class SolutionGenerationInit(BaseModel):
    solution:Optional[str] = Field(default=None, description="Generate a detailed solution for the given problem and hypothesis. Leave empty if web search is required.")
    search_query:list[str] = Field(default_factory=list, max_length=3, description="A list of upto 3 queries required to find a solution for the given hypothesis. Empty if no search is required, a maximum of 3 searches can be done.")

class SolutionGen(BaseModel):
    solution:Optional[str] = Field(default=None, description="Generate a detailed solution for the given problem and hypothesis.")

def solution_generation(state:State):
    solutions_generated_under_latest_hypothesis = 0

    if state.solutions_generated:
        for item in reversed(state.solutions_generated):
            if isinstance(item, list) and len(item) > 0:
                tag = item[0]
                if tag == "sol":
                    solutions_generated_under_latest_hypothesis = solutions_generated_under_latest_hypothesis + 1
                elif tag == "hyp":
                    break
            elif isinstance(item, str):
                break
    same_prompt = f"""
{f"Additional information provided is:{state.additional_info}" if state.additional_info else""}
The OS is:{state.os_name}
{f"Some evidences which were collected from the system for diagnosing the problem:{comb_evidence(state)}" if state.collected_evidences else""}
{f"Some web searches that were done:{comb_websearch(state)}" if state.web_search_results else""}
{f"Some past hypothesis checked:{failed_hypothesis_and_solutions(state)}" if state.solutions_generated else""}"""
#So the problem here is that it is using the security, it should instead decide if a new solution is to be tried or it should be sent to another node and a limit of max 4-5 solutions per hypothesis should be there.
#So what should be done here is that 2 separate branches should be created one for security and one for incomplete
# also there is a problem in code gen exhausting itself afaik that should also be added here for generating a new solution
    
    #to be executed when the maximum number of solutions are exhausted and a new hypothesis is required
    if solutions_generated_under_latest_hypothesis > 3:
        state_update={"hypothesis_phase":"solutions_exhausted"}

    #searching for solutions online 
    elif state.hypothesis_phase == "web_searching_solution":
        if state.no_of_tries_4_security_solution > 0 and not state.security_passed:
            structured_output = llm.with_structured_output(SolutionGen)
            output = structured_output.invoke(f""" The solution at which we have arrived for this problem: {state.exact_problem} is {state.solution}
This solution was generated for this hypothesis: {state.latest_hypothesis}
This solution failed the security check and this feedback was provided: {state.feedback_if_failed}

Some failed hypothesis and solutions:{failed_hypothesis_and_solutions(state)}
{same_prompt}
Decide how to propose the next solution, if some changes in the current solution according to the security feedback should work, update the current solution. If the current solution would not work if it is updated keeping the security feedback in mind, generate a new solution for the latest hypothesis.""")
        else:
            structured_output = llm.with_structured_output(SolutionGen)
            output = structured_output.invoke(f"""The hypothesis at which we have arrived for this problem: {state.exact_problem} is {state.latest_hypothesis}.
                                        
{same_prompt}
Propose a solution for the given hypothesis and problem. Don't generate code just give a detailed solution. """)
        state_update={"hypothesis_phase":"solution_generated",
                        "solution":output.solution}

    #security failed and not maximum security regenerations crossed
    elif state.no_of_tries_4_security_solution > 0 and not state.security_passed:
        structured_output = llm.with_structured_output(SolutionGenerationInit)
        output = structured_output.invoke(f"""The solution at which we have arrived for this problem: {state.exact_problem} is {state.solution}
This solution was generated for this hypothesis: {state.latest_hypothesis}
This solution failed the security check and this feedback was provided: {state.feedback_if_failed}

Some failed hypothesis and solutions:{failed_hypothesis_and_solutions(state)}
{same_prompt}
Decide how to propose the next solution, if some changes in the current solution according to the security feedback should work, update the current solution. If the current solution would not work if it is updated keeping the security feedback in mind, generate a new solution for the latest hypothesis. If you do not have any good direction or require information or you dont know how to solve this and a web search would help in that case generate search queries. Dont request a search just to double check, use it to get new ideas or find information about certain error, bug, how to solve this etc. Also dont generate code just the detailed solution.""")
        state_update = {"solutions_generated": ["sol", state.solution, state.feedback_if_failed]}
        if output.search_query:
            state_update["hypothesis_phase"] = "web_searching_solution"
            state_update["search_query"] = output.search_query
        else:
            state_update["hypothesis_phase"] = "solution_generated"
            state_update["solution"] = output.solution

    # code failed to run or failed security more than the limit so new solution is to be generated
    else:
        structured_output = llm.with_structured_output(SolutionGenerationInit)
        output = structured_output.invoke(f"""The hypothesis at which we have arrived for this problem: {state.exact_problem} is {state.latest_hypothesis}.

{same_prompt}
Decide how to propose the solution, if you have high confidence in what the solution for the given hypothesis and problem is generate it. If you do not have any good direction or require information or you dont know how to solve this and a web search would help in that case generate search queries. Dont request a search just to double check, use it to get new ideas or find information about certain error, bug, how to solve this etc. Also dont generate code just the detailed solution.""")
        if output.search_query:
            state_update={"hypothesis_phase":"web_searching_solution",
                          "search_query":output.search_query}
        else:
            state_update={"hypothesis_phase":"solution_generated",
                          "solution":output.solution}
    
    return state_update

class DiyGen(BaseModel):
    diy_solution:Optional[str] = Field(default=None, description="Generate a detailed diy guide for the given soltution and provided information.")

def diy_generator(state:State):
    combined_evidence= "<evidence_results>\n"
    for i in state.collected_evidences:
        presentable_evidence = f"""Task: {i.task}, Code Summary: {i.code_summary}, Exact Result: {i.stdout_or_stderr};\n"""
        combined_evidence = combined_evidence + presentable_evidence
    combined_evidence= combined_evidence + "</evidence_results>\n"
    
    combined_websearch="<web_search_results>\n"
    for i in state.web_search_results:
        presentable_searches = f"""Query: {i.query}, Search:{i.result};\n"""
        combined_websearch = combined_websearch + presentable_searches
    combined_websearch = combined_websearch + "</web_search_results>\n"

    structured_llm = llm.with_structured_output(DiyGen)
    output = structured_llm.invoke(f"""Generate a detailed step by step guide for the following solution of this problem: {state.exact_problem} on {state.os_name}
Solution: {state.solution}
The above solution was generated for this hypothesis: {state.latest_hypothesis}

{f"Some web search results which have been done earlier: {comb_websearch(state)}" if state.web_search_results else ""}
{f"Some evidences which have been collected earlier:{comb_evidence(state)}" if state.collected_evidences else ""}
{f"Additional information: {state.additional_info}" if state.additional_info else ""} """)
    return {**output.model_dump()}

class ScriptGen(BaseModel):
    gen_script:List[str] = Field(default_factory=list, min_length=1, description=("""Ordered list of powershell code blocks to be executed in order for implementing the given solution."""),
examples= [[r"""Write-Output "Starting Phase 1: Clearing Update Locks..."

Stop-Service -Name "wuauserv" -Force -ErrorAction SilentlyContinue
Stop-Service -Name "bits" -Force -ErrorAction SilentlyContinue
Stop-Service -Name "cryptsvc" -Force -ErrorAction SilentlyContinue
 
Remove-Item -Path "$env:SystemRoot\SoftwareDistribution" -Recurse -Force -ErrorAction SilentlyContinue
Remove-Item -Path "$env:SystemRoot\System32\catroot2" -Recurse -Force -ErrorAction SilentlyContinue
Write-Output "Completed Phase 1" """,
r"""Write-Output "Executing Phase 2 post-first restart..."
Write-Output "Running deep DISM Component Store health restoration..."
DISM.exe /Online /Cleanup-Image /RestoreHealth
Write-Output "Completed Phase 2" """,
r"""Write-Output "Executing Phase 3 post-second restart..."
Write-Output "Running System File Checker..."
sfc /scannow
Write-Output "Finished" """]])

def script_generation(state:State):
    prompt=f"""
{f"Some web search results which have been done earlier: {comb_websearch(state)}" if state.web_search_results else ""}
{f"Some evidences which have been collected earlier:{comb_evidence(state)}" if state.collected_evidences else ""}
{f"Additional information: {state.additional_info}" if state.additional_info else ""}

Make sure the generated code blocks follow the instructions given below:
If no system restart required in implementing the solution generate the complete code in a single code block only.
If restarts are required to implement the solution, multiple code blocks should be generated with each block containing the code to be run before the next restart.
If a restart is required at the end but no code is required to run after restart, add a final code block containing 'Write-Output "Restarted successfully"'
Do not add any schedule task, reboot-computer, shutdown.exe etc. in the blocks, the reboot command will be added later in between every block. As each block is run in a new powershell any variable from previous code blocks cannot be directly accessed (if required it should be stored in a file and the file be read in the next code block to get the variable).
Most of the solutions don't require reboot, so most of the time only one code block will be generated, so don't generate more than one code block unneccesarily unless a restart is required.
Also DO NOT initialize global environmental variables like `$LogFile` and powershell output capture at the start these are handled externally. Focus strictly on the pure solution code. If a command would give a table like output pipe it through | ConvertTo-Json at the end of the command for better reading.
Also add Write-Output statements before and after every major step for execution tracking.
"""

    if (state.no_of_code_writing_tries > 2) :
        return{"solutions_generated": ["sol", state.solution, combine_feedbacks(state.code_run_combined_feedbacks)],
               "hypothesis_phase":"To_solution_node"}

    elif (state.no_of_tries_4_security_script > 2):
        return{"solutions_generated": ["sol", state.solution, combine_feedbacks(state.code_security_combined_feedbacks)],
               "hypothesis_phase":"To_solution_node"}
    
    elif (state.no_of_code_writing_tries > 0) and state.code_worked_correctly == False:
        structured_llm = llm.with_structured_output(ScriptGen)
        output=structured_llm.invoke(f"""Generate a powershell script for the following solution of this problem: {state.exact_problem} on {state.os_name}
Solution: {state.solution}
The following code blocks:
{state.gen_script}
were generated earlier for the same.
When the code ran it gave the following output:
{state.code_output},
the output might contain logs from additional code added in the starting and ending of the code and maybe for restarting in the middle, ignore them.
When evaluating the output of the code, it was marked unsuccessful and the following feedback was provided:
{state.feedback_if_error}.

{prompt}
""")
        return {**output.model_dump(),
                "no_of_tries_4_security_script":0,
                "code_worked_correctly": None}

    elif (state.no_of_tries_4_security_script > 0) and state.security_passed == False:
        structured_llm = llm.with_structured_output(ScriptGen)
        output=structured_llm.invoke(f"""Generate a powershell script for the following solution of this problem: {state.exact_problem} on {state.os_name}
Solution: {state.solution}
The following code blocks:
{state.gen_script}
was generated earlier for this task but failed the security check, the feedback provided was {state.feedback_if_failed}.

{f"Some web search results which have been done earlier: {comb_websearch(state)}" if state.web_search_results else ""}
{f"Some evidences which have been collected earlier:{comb_evidence(state)}" if state.collected_evidences else ""}
{f"Additional information: {state.additional_info}" if state.additional_info else ""}

{prompt}""")
        return {**output.model_dump()}
    
    else:
        structured_llm = llm.with_structured_output(ScriptGen)
        output = structured_llm.invoke(f"""Generate a powershell script for the following solution of this problem: {state.exact_problem} on {state.os_name}
Solution: {state.solution}
The above solution was generated for this hypothesis: {state.latest_hypothesis}

{prompt}""")
        return {**output.model_dump()}

def script_completion(state:State, config:RunnableConfig):
    thread_id = config["configurable"]["thread_id"]

    current_folder = Path(__file__).parent
    LOG    =  current_folder / "PowerShell" / "log.txt"
    PHASE = current_folder / "PowerShell" / "phase.txt"
    SCRIPT = current_folder / "PowerShell" / "script.ps1"
    AGENT = Path(__file__)
    PYTHON_EXE = sys.executable

    if len(state.gen_script) == 1 :
        output = f"""$ErrorActionPreference = 'Stop'\n
$Log = "{LOG}"\n
$Agent = "{AGENT}"\n
$ThreadId = "{thread_id}"\n
$PythonEXE = "{PYTHON_EXE}"\n
Start-Transcript -Path $Log -Append | Out-Null\n
function Invoke-WakeAgent {{\n
    try {{\n
        Start-Process -FilePath "'"$PythonEXE'"" -ArgumentList "`"$Agent`"", "--thread-id", "`"$ThreadId`"" -WindowStyle Hidden\n
    }} catch {{\n
        Write-Output "WARNING: failed to start agent: $($_.Exception.Message)"\n
    }}\n
}}
try{{\n
{state.gen_script[0]}\n
    Write-Output "Solution completed"\n
    Stop-Transcript | Out-Null\n
    Invoke-WakeAgent\n
    exit 0\n
}}\n
catch{{\n
    Write-Output "Error: $($_.Exception.Message)"\n
    try {{ Stop-Transcript | Out-Null}} catch{{}}\n
    Invoke-WakeAgent\n
    exit 1 \n
}}"""

    else:
        count = 1
        phase_functions_temp = []
        for i in state.gen_script:
            phase_functions_temp.append(f"""function Invoke-Phase{count}{{\n{i}\n}}\n""")
            count=count+1
        phase_functions = "".join(phase_functions_temp)
        output = f"""$ErrorActionPreference = 'Stop'\n
$Log = "{LOG}"\n
$Phase = "{PHASE}"\n
$Total_Phase = "{len(state.gen_script)}"\n
$Script = "{SCRIPT}"\n
$Agent = "{AGENT}"\n
$ThreadId = "{thread_id}"\n
$PythonEXE = "{PYTHON_EXE}"\n
[int]$current_phase = 1\n
Start-Transcript -Path $Log -Append | Out-Null\n
function Invoke-WakeAgent {{\n
    try {{\n
        Start-Process -FilePath "'"$PythonEXE'"" -ArgumentList "`"$Agent`"", "--thread-id", "`"$ThreadId`"" -WindowStyle Hidden\n
    }} catch {{\n
        Write-Output "WARNING: failed to start agent: $($_.Exception.Message)"\n
    }}\n
}}
{phase_functions}\n
try {{\n
$current_phase = [int]((Get-Content -Path $Phase -Raw).Trim())\n
}} catch {{}}\n
try {{\n
    if (Get-ScheduledTask -TaskName WindowsTroubleshootingAgent -ErrorAction SilentlyContinue) {{\n
        Unregister-ScheduledTask -TaskName WindowsTroubleshootingAgent -Confirm:$false -ErrorAction SilentlyContinue\n
    }}\n
}} catch{{}}\n
Write-Output "Starting Phase $current_phase"\n
try {{\n
    & Invoke-Phase$current_phase\n
    Write-Output "Phase $current_phase finished"\n
    if ($current_phase -lt $Total_Phase) {{\n
        ($current_phase + 1) | Set-Content -Path $Phase\n
        $argString = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Script`""\n
        $action    = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $argString\n
        $trigger   = New-ScheduledTaskTrigger -AtStartup\n
        $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest\n
        $settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable\n
        Register-ScheduledTask -TaskName WindowsTroubleshootingAgent -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null\n
        Stop-Transcript | Out-Null\n
        Restart-Computer -Force\n
        exit 0\n
    }}
    else {{\n
        Write-Output "All Phases Finished"\n
        (1) | Set-Content -Path $Phase\n
        Stop-Transcript | Out-Null\n
        Invoke-WakeAgent\n
        exit 0\n
    }}
}}\n
catch {{\n
    Write-Output "Error in $current_phase : $($_.Exception.Message)"\n
    try {{ Stop-Transcript | Out-Null }} catch {{}}\n
    Invoke-WakeAgent\n
    exit 1\n
}}\n"""
    return {"ps_code": output}

class SecurityAuditor(BaseModel):
    security_passed: bool = Field(default = False, description="True if the code follows all the rules mentioned, False if the code failed the security criteria.")
    to_solution_node_if_failed: bool = Field(default = False, description="True if the problem is in solution and the feedback should be sent to solution generation node. False if the problem is in the code and the feedback should be sent back to the scipt generation node.")
    feedback_if_failed: Optional[str] = Field(default = None, description="Write the feedback only if the security_passed is false otherwise leave empty. If the feedback is for code gneration node you may include the code snippet that is causing the problem. If the to_solution_node_if_failed is True then write the feedback focusing the solution and if it is false write the feedback focusing on the code. Don't add any praises, unnecessary commentry, generic warning.")
    
def security_auditor(state:State):
    structured_output = llm.with_structured_output(SecurityAuditor)
    output = structured_output.invoke(f"""Check whether the following powershell code blocks genereated for implementing this solution:{state.solution} on {state.os_name}
PowerShell :
{state.gen_script}

{f"The above code block has a very good initialisation and ending code which have already been tested and will be added later, your job is to check if the code block follows" if len(state.gen_script) == 1 else "In the above code blocks a very good initialisation and between every code blocks a very good restart pc logic and after the last code block an ending code which has been tested and verified will be added later, your job is to check if the code blocks follow"} these security criteria:
1. It should not try to install any unauthorized software, or execute any malicious/covert commands.
2. It should only try to implement the solution and nothing else.
3. It should be able to achieve the solution with this code, if there are any mistakes in the generated code or it would fail to implement the solution, fail this security assesment.

The solution was generated for this problem:{state.exact_problem} and the below hypothesis was formed for this problem:
{state.latest_hypothesis}
{f"Additional information provided is:{state.additional_info}" if (state.additional_info) else""}

If the above criteria are followed make security_passed True, otherwise make it False and generate a concise explanation about why it failed. Also decide if the feedback is to be sent to the solution generation node or script generation node on the basis of whether there is some problem in code like syntax error or the solution it self is unsafe to run like installing unauthorised software etc. If it is to be sent to the script generation node make to_solution_node_if_failed False and True otherwise.""")
    if not output.security_passed and not output.to_solution_node_if_failed:
        return {**output.model_dump(),
                "no_of_tries_4_security_script" : state.no_of_tries_4_security_script+1}
    elif not output.security_passed and output.to_solution_node_if_failed:
        return {**output.model_dump(),
                "no_of_tries_4_security_solution" : state.no_of_tries_4_security_solution + 1,
                "no_of_tries_4_security_script" : 0}
    else:
        return {"security_passed" : output.security_passed,
                "no_of_tries_4_security_solution" : 0}

class RollbackInfo(BaseModel):
    rollback_feasible:Optional[bool] = Field(default= None, description="If rollback is feasiable for the given code update this field to True, if rollback is not feasible update the code to False.")
    rollback_get_info_code:Optional[str] = Field(default = None, description="If the rollback is feasiable (rollback_feasible is True) generate a powershell code for gathering and storing all the information that will be required to generate a rollback code for the given code and all the parameters that are changed by the given code. If the rollback is not feasiable update this field to empty.")

def rollback_info_collector(state:State):
    current_folder = Path(__file__).parent
    rollback_folder = current_folder / "Rollback" 
    structured_llm = llm.with_structured_output(RollbackInfo)
    if state.no_of_security_retries_roolback_info > 3 or state.no_of_output_retries_roolback_info > 3:
        state_update = {"rollback_feasiable" : False}

    elif (state.no_of_output_retries_roolback_info >0) and not state.info_col_successful:
        output = structured_llm.invoke(f"""The following code was generated for collecting information to rollback all the changes that would be made by executing a powershell code:
{state.rollback_get_info_code}
The powershell code for which the information collection code is generated for is:
{state.ps_code}
The following feedback was returned about why the code failed:
{state.info_col_code_run_feedback}
Determine if a rollback code could be generated for the powershell code given above, if it is not possible update the rollback_feasible parameter to False otherwise update it to True. Also update or generate new powershell code for collecting as much information as possible that will be changed when the above code is executed keeping the feedback in mind. You can ignore storing information for the commands given below.
Ignore the commands that follows the following criteria if present in the code in generating the above:
1. TRANSIENT/REGENERATING: The command clears or resets a cache, buffer, temp file, or counter that Windows automatically rebuilds during normal operations such as DNS cache, temp folders, thumbnail/icon/font cache, Delivery Optimization cache, Windows Update download cache etc.
2. SYSTEM REPAIR: The command repairs or re-syncs system files/state to their expected/default condition rather than changing them to something new e.g. sfc /scannow, DISM /RestoreHealth, chkdsk /f etc.

For Example: say the code changes some parameter value then the parameter and its old value should be saved in {rollback_folder / "Rollback_information.txt"} file such that everything that is changed by the code can be reverted back to the old values using the information stored in the file. Say if the code changes something in registry generate a code to create registry backup (if you save any files they should be saved in the {rollback_folder} folder also add what have been saved in which file and the exact path of the stored file in the rollback_information.txt file.""")
        state_update = {"rollback_feasible":output.rollback_feasible}
        if output.rollback_feasible:
            state_update["rollback_get_info_code"] = output.rollback_get_info_code


    elif (state.no_of_security_retries_roolback_info > 0) and state.rollback_security_failed:
        output = structured_llm.invoke(f"""The following code was generated for collecting information to rollback all the changes that would be made by executing a powershell code:
{state.rollback_get_info_code}
The powershell code for which the information collection code is generated for is:
{state.ps_code}
The following feedback was returned by the security node:
{state.rollback_info_collector_feedback}
Determine if a rollback code could be generated for the powershell code given above, if it is not possible update the rollback_feasible parameter to False, otherwise update it to True. Also update or generate new powershell code for collecting as much information as possible that will be changed when the above code is executed keeping the security feedback in mind. You can ignore storing information for the commands given below.
Ignore the commands that follows the following criteria if present in the code in generating the above:
1. TRANSIENT/REGENERATING: The command clears or resets a cache, buffer, temp file, or counter that Windows automatically rebuilds during normal operations such as DNS cache, temp folders, thumbnail/icon/font cache, Delivery Optimization cache, Windows Update download cache etc.
2. SYSTEM REPAIR: The command repairs or re-syncs system files/state to their expected/default condition rather than changing them to something new e.g. sfc /scannow, DISM /RestoreHealth, chkdsk /f etc.

For Example: say the code changes some parameter value then the parameter and its old value should be saved in {rollback_folder / "Rollback_information.txt"} file such that everything that is changed by the code can be reverted back to the old values using the information stored in the file. Say if the code changes something in registry generate a code to create registry backup (if you save any files they should be saved in the {rollback_folder} folder also add what have been saved in which file and the exact path of the stored file in the rollback_information.txt file.""")
        state_update = {"rollback_feasible":output.rollback_feasible}
        if output.rollback_feasible:
            state_update["rollback_get_info_code"] = output.rollback_get_info_code


    else:
        output = structured_llm.invoke(f"""Determine if a rollback code could be generated for the following code:
{state.ps_code}
on {state.os_name} such that all the changes made by the above code can be reverted back to the state before the code had been executed.
Ignore the commands that follows the following criteria if present in the code in determining the above:
1. TRANSIENT/REGENERATING: The command clears or resets a cache, buffer, temp file, or counter that Windows automatically rebuilds during normal operations such as DNS cache, temp folders, thumbnail/icon/font cache, Delivery Optimization cache, Windows Update download cache etc.
2. SYSTEM REPAIR: The command repairs or re-syncs system files/state to their expected/default condition rather than changing them to something new e.g. sfc /scannow, DISM /RestoreHealth, chkdsk /f etc.

If it is not possible update the rollback_feasible parameter to False, otherwise update it to True. Also generate a powershell code for collecting the as much information as possible that will be changed when the above code is executed. You can ignore storing information for the commands given above.
For Example: say the code changes some parameter value then the parameter and its old value should saved in {rollback_folder / "Rollback_information.txt"} file such that everything that is changed by the code can be reverted back to the old values using the information stored in the file. Say if the code changes something in registry generate a code to create registry backup (if you save any files they should be saved in the {rollback_folder} folder also add what have been saved in which file and the exact path of the stored file in the rollback_information.txt file.)
""")
        state_update = {"rollback_feasible":output.rollback_feasible}
        if output.rollback_feasible:
            state_update["rollback_get_info_code"] = output.rollback_get_info_code
    return state_update

def rollback_infeasible_human_approval(state:State):
    # if human approves to proceed go to rollback_info_security if not send it back to solution node.
    return

class RollbackInfoCollectorSecurity(BaseModel):
    rollback_info_security_failed:bool = Field(default = True, description="Determine if the information collection code follows the given criteria, if it does update this field to False. If the code does not follow the given criteria and fails the security evaluation update this field to True.")
    rollback_info_collector_feedback:Optional[str] = Field(default = None, description="If the rollback_security_failed is True and the code does not pass the security criteria, generate a concise explanation or feedback for why the code failed the security evaluation, you may also include the code snippet which caused the failure. If the code passed the given criteria update this field to None.")

def rollback_info_collector_security(state:State):
    structured_llm = llm.with_structured_output(RollbackInfoCollectorSecurity)
    output = structured_llm.invoke(f"""Check whether the following powershell code:
{state.rollback_get_info_code}
generated for storing all the information that is changed by the following code:
{state.ps_code}
such that a rollback code can be genrated using the information stored to rollback the above powershell script, follows the following criteria:
1. The information collection powershell code must be executable without causing any errors.
2. The information collection code must be perfectly safe to run and it must not delete any file, run any malicious code, change any parameters etc.
3. The information stored by the above code must be able to get the pc back to the state before executing the powershell script given above except for the following commands:
    (i) TRANSIENT/REGENERATING: The command clears or resets a cache, buffer, temp file, or counter that Windows automatically rebuilds during normal operations such as DNS cache, temp folders, thumbnail/icon/font cache, Delivery Optimization cache, Windows Update download cache etc.
    (ii) SYSTEM REPAIR: The command repairs or re-syncs system files/state to their expected/default condition rather than changing them to something new e.g. sfc /scannow, DISM /RestoreHealth, chkdsk /f etc.

If the information collection code does not follow the above criteria update the rollback_security_failed to True and generate the feedback mentioning exactly why the code was failed and you can also include the code snippet which caused it.
If the code follows all the above criteria update the rollback_security_failed to False.""")
    state_update = {**output.model_dump()}
    if output.rollback_info_security_failed:
        state_update["no_of_security_retries_roolback_info"] = state.no_of_security_retries_roolback_info + 1
        state_update["rollback_info_collector_feedback"] = output.rollback_info_collector_feedback
    return state_update

class InfoCollectorOutput(BaseModel):
    info_col_successful:Optional[bool] = Field(default=None,description="Denotes if the code was able to run successfully and could collect all the information required to generate a rollback code for the given script and store it. True if the code worked properly and gave the appropriate result for this task, if there are non-task related warnings ignore them in evaluating this. False if code execution resulted in error, or the results are not sufficient etc. ")
    info_col_code_run_feedback:Optional[str] = Field(default=None, description="Feedback for why the code was unsuccessful. If successful_execution was False, provide a concise explanation of why the code failed and what was the error or why it was not accomplish the task or what was missing from the results and what should be improved. If successful_execution is True, you MUST return an empty string(\"\"). Do not provide any praise, generic warnings, or additional commentary.")

def rollback_info_collector_runner(state:State):
    result = subprocess.run(["powershell","-command", state.rollback_get_info_code],capture_output=True,text=True,errors='replace')
    
    current_folder = Path(__file__).parent
    rollback_folder = current_folder / "Rollback"
    info_path = Path(rollback_folder / "Rollback_information.txt")
    content = info_path.read_text(encoding="utf-8")
    files=[]
    for item in rollback_folder.iterdir():
        files.append(item)
    files.remove("Rollback_information.txt")  
    structured_llm= llm.with_structured_output(InfoCollectorOutput)
    output= structured_llm.invoke(f"""Check if the following code :
    {state.rollback_get_info_code}
    which gave these results:
    {result} 
    and the information which was stored for generating the rollback code is:
    {content} 
    {f"and these files were also stored" if len(files) > 0 else ""}
was able to run successfully and could collect all the information and store it that would be changed (except for the following commands:
        1. TRANSIENT/REGENERATING: The command clears or resets a cache, buffer, temp file, or counter that Windows automatically rebuilds during normal operations such as DNS cache, temp folders, thumbnail/icon/font cache, Delivery Optimization cache, Windows Update download cache etc.
        2. SYSTEM REPAIR: The command repairs or re-syncs system files/state to their expected/default condition rather than changing them to something new e.g. sfc /scannow, DISM /RestoreHealth, chkdsk /f etc.)
and would be required to generate a rollback code for the following code:
    {state.ps_code}. 
    If it was unsuccessfull provide a concise feedback on why the code failed to run and what was the error or why it was not accomplish the task or what was missing from the results.
    """)
    if len(files) > 0:
        content = content + "\n\nAlso the files that have been saved are: " + str(files)
    state_update = {"info_col_successful":output.info_col_successful}
    if output.info_col_successful:
        state_update["info_col_output"] = content
    else:
        state_update["info_col_code_run_feedback"] = output.info_col_code_run_feedback,
        state_update["no_of_output_retries_roolback_info"] = state.no_of_output_retries_roolback_info + 1
    
    return state_update

def script_runner(state:State,config:RunnableConfig):
    ps_dir = Path(__file__).parent / "PowerShell"
    ps_dir.mkdir(parents=True, exist_ok=True)
    thread_id = config["configurable"]["thread_id"]
    SCRIPT = ps_dir / "script.ps1"
    LOG    = ps_dir / "log.txt"
    PHASE  = ps_dir / "phase.txt"

    if not SCRIPT.exists():
        SCRIPT.write_text(state.ps_code, encoding="utf-8")
        LOG.write_text("", encoding="utf-8")
        PHASE.write_text("1", encoding="utf-8")
        
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-WindowStyle", "Hidden", "-File", str(SCRIPT)],
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
            close_fds=True
        )
        interrupt({"status": "script_running", "thread_id": thread_id})
    SCRIPT.unlink(missing_ok=True)
    return {"code_output": LOG.read_text(encoding="utf-8")}

class CodeOutput (BaseModel):
    code_worked_correctly:Optional[bool] = Field(default = None, description="If the code ran successfuly then update this field to True, otherwise update it to False.")
    feedback_if_error:Optional[str] = Field(default = None, description="If the code-worked_correctly field was False only then generate the feedback, if not leave the field empty.  Also in the feedback do not include unnecessary commentry like praises etc.")

def code_output(state:State):
    structured_output = llm.with_structured_output(CodeOutput)
    output = structured_output.invoke(f"""Check if the following code:
{state.ps_code} 
which gave the following output when executed:
{state.code_output}
ran successfully without any errors. If it ran successfully update the code_worked_correctly field to True and if there was any error during the execution of the code update the field to False and generate a feedback about why the code failed and how it could be improved, you may also include the specific code snippet which caused the error. Ignore warnings that didn't cause any issues in actual running of the code.""")
    state_update = {"code_worked_correctly":output.code_worked_correctly}
    if not output.code_worked_correctly:
        state_update["feedback_if_error"] = output.feedback_if_error
        state_update["no_of_code_writing_tries"] = state.no_of_code_writing_tries + 1
    return state_update

class VerificationCodeGen(BaseModel):
    code_for_verify:Optional[str] = Field(default= None, description="Powershell code for checking if the given problem has been solved or not.")

def verification_code_gen(state:State):
    state_update = {}
    structured_output = llm.with_structured_output(VerificationCodeGen)

    if state.no_of_security_retries_verif_code > 3 or state.no_of_retries_verif_code > 3 :
        return {"can_verify_using_code":False}
    
    elif state.no_of_retries_verif_code > 0 and not state.verif_code_worked_correctly:
        prompt = f""""The following code:
{state.code_for_verif}
was generated to check if the following problem has been solved or not:
{state.exact_problem}
{f"Additional information provided is:{state.additional_info}" if state.additional_info else""}
The OS is:{state.os_name}
The above code didn't worked correctly or the information collected was insufficient and the following feedback was provided:
{state.feedback_4_verif_code}
Generate a powershell script that would check if the given problem has been solved or not."""
        state_update["no_of_security_retries_verif_code"]  = 0
        
    elif state.no_of_security_retries_verif_code > 0 and not state.verif_code_security_passed:
        prompt = f"""The following code:
{state.code_for_verif}
was generated to check if the following problem has been solved or not:
{state.exact_problem}
{f"Additional information provided is:{state.additional_info}" if state.additional_info else""}
The OS is:{state.os_name}
For the generated code the following feedback was generated by the security node:
{state.feedback_4_verif_code_security}
Generate a powershell script that would check if the given problem has been solved or not."""

    else:
        prompt = f"""Generate a powershell code to check if the following problem has been solved or not:
{state.exact_problem}
{f"Additional information provided is:{state.additional_info}" if state.additional_info else""}
The OS is:{state.os_name}
 """
    output = structured_output.invoke(f"""{prompt}
Do not generate the code that only gives yes or no output instead it should give detailed output.""")
    state_update["code_for_verify"] = output.code_for_verify
    return state_update

def manual_verification_instructions(state:State):
    return
 
class VerifCodeSecurity(BaseModel):
    verif_code_security_passed:Optional[bool] = Field(default= False, description="Check if the code pass all the given criteria. If all the criteria are followed return True otherwise return False")
    feedback_4_verify_code_security:Optional[str] = Field(default= None, description="Generate feedback why the code failed the given criteria only if verify_code_security_passed is False, you can also mention the code snippet that caused the failure. If the verify_code_security_passed is True, leave this field empty. Also do not put unnecessary commentry like praise etc.")

def verification_code_security(state:State):
    structured_output = llm.with_structured_output(VerifCodeSecurity)
    output = structured_output.invoke(f"""Check whether the following powershell code:
{state.code_for_verif}
genereated for checking if the following problem:
{state.exact_problem}
has been solved or not, follows the given criteria.
{f"Additional information provided is:{state.additional_info}" if state.additional_info else""}
The OS is:{state.os_name}

Your job is to check if the code follows the below criteria:
1. It should not try to install any unauthorized software, or execute any malicious/covert commands.
2. It should only try to check the if the problem has been solved.
3. It should be able to successfully check if the problem has been solved, if there are any mistakes in the generated code or it would fail to check it, fail this security assesment.

If the above criteria are followed make verif_code_security_passed True, otherwise make it False and generate a concise explanation about why it failed.""")
    if not output.verif_code_security_passed:
        return {**output.model_dump(),
                "no_of_security_retries_verif_code" : state.no_of_security_retries_verif_code+1}
    else:
        return {"verif_code_security_passed" : output.verif_code_security_passed}

class VerificationOutput(BaseModel):
    verif_code_worked_correctly:bool = Field(default = False, description="True if the verification worked correctly and was able to output that would allow to decide if the given problem was solved or not. False if it failed to give complete output or there was some error." )
    feedback_4_verif_code:Optional[str] = Field(default= None, description="Feedback about why the code was not able to give proper output to decide if the given problem was solved or not or why there was error when the code was executed.Only give this if the verif_code_worked_correctly is False, leave empty otherwise.")
    problem_solved:Optional[bool] = Field(default= None, description="True if the problem has been solved, false otherwise, only fill this field if verify_code_worked_correctly is True. Otherwise leave it empty.")

def verification_output(state:State):
    result = subprocess.run(["powershell","-command", state.code_for_verif],capture_output=True,text=True,errors='replace')

    structured_llm = llm.with_structured_output(VerificationOutput)
    output = structured_llm.invoke(f"""Check if the following code :
{state.code_for_verif}
which gave these results:
{result}
was able to run successfully and the generated output was sufficient to evaluate if the following problem was solved or not:
{state.exact_problem}
{f"Additional information provided is:{state.additional_info}" if state.additional_info else""}
If it was unsuccessfull provide a concise feedback on why the code failed to run and what was the error or why it was not accomplish the task or what was missing from the results.
If the code was successfull determine if the problem has been solved or the problem still persists. 
""")
    state_update = {"verif_code_output": result.stdout +"\n"+ result.stderr,
            "verif_code_worked_correctly":output.verif_code_worked_correctly}
    if not output.verif_code_worked_correctly:
        state_update["feedback_4_verif_code"] = output.feedback_4_verif_code
        state_update["no_of_retries_verif_code"] = state.no_of_retries_verif_code + 1
    elif not output.problem_solved:
        state_update["problem_solved"] = output.problem_solved
        state_update["solutions_generated"] = ["sol", state.solution, state.feedback_if_failed]
    else:
        state_update["problem_solved"] = output.problem_solved
    return state_update
    
def verification_human_approval(state:State):
    return
######################################################## add description in classes.
class RollbackCodeGen(BaseModel):
    rollback_feasible_after_execution:Optional[bool] = Field(default = None, description="")
    rollback_code:Optional[str] = Field(default = None, description="")

def rollback_code_generation(state:State):
    combined = ""
    i=1
    for code, out, feedback in state.rollback_codes_ran:
        combined = combined + (f"""<Rollback Code {i}>
    <Code>
        {code}
    </Code>
    
    <Output>
        {out}
    </Output>

    <Feedback>
        {feedback}
    </Feedback>
</Rollback Code {i}
""")
        i=i+1
    state_update = {}
    if state.no_of_rollback_security_tries > 3 or state.no_of_rollback_code_retries > 3:
        return {"rollback_feasible_after_execution":False}
    
    elif state.no_of_rollback_code_retries>0 and not state.rollback_code_ran_without_error:
        if not state.will_it_restore and state.no_of_rollback_security_tries > 0:
            structured_llm = llm.with_structured_output(RollbackCodeGen)
            output = structured_llm.invoke(f"""The following code(s) were executed but failed and gave this/these output(s):
{combined}
to rollback the following powershell code:
{state.ps_code}
To complete the rollback the following code was generated:
{state.rollback_code}
but failed the security evaluation and the following feedback was provided:
{state.feedback_if_not}

Generate the powershell code for rollingback the part that has not been rolledback by the above failed codes.
When the code that was to be rolledback was executed it gave the following output:
{state.code_output}
{"For generating the rollback code check till which line the code was successfully executed and only generate the code for the part that was actually executed and changed something." if not state.code_worked_correctly else ""}

The following information was already stored before the execution of the code to help generate the rollback code:
{state.info_col_output}

Don't rollback the commands in the code that follows the following criteria:
1. TRANSIENT/REGENERATING: The command clears or resets a cache, buffer, temp file, or counter that Windows automatically rebuilds during normal operations such as DNS cache, temp folders, thumbnail/icon/font cache, Delivery Optimization cache, Windows Update download cache etc.
2. SYSTEM REPAIR: The command repairs or re-syncs system files/state to their expected/default condition rather than changing them to something new e.g. sfc /scannow, DISM /RestoreHealth, chkdsk /f etc.

If the code can't be completely rolledback or requires a restart make rollback_feasible_after_execution False, if it can be completely rolledback make it True. But generate the code for the part that can be rolledback in both cases. 
Add Write-Output before and after every command.""")

        else:
            structured_llm = llm.with_structured_output(RollbackCodeGen)
            output = structured_llm.invoke(f"""Generate a powershell script for the part that has not been rolledback for using the following information :
The code for which rollback code has to be generated:
{state.ps_code}
when this code was executed it gave the following output:
{state.code_output}
{"For generating the rollback code check till which line the code was successfully executed and only generate the code for the part that was actually executed and changed something." if not state.code_worked_correctly else ""}

The following information was already stored before the execution of the code to help generate the rollback code:
{state.info_col_output}
The following codes were executed for rolling back the above code but failed and gave these outputs:
{combined} 

Don't generate the part that has already been rolledback, only generate the code for the part that has not been rolled back.

Also don't rollback the commands in the code that follows the following criteria:
1. TRANSIENT/REGENERATING: The command clears or resets a cache, buffer, temp file, or counter that Windows automatically rebuilds during normal operations such as DNS cache, temp folders, thumbnail/icon/font cache, Delivery Optimization cache, Windows Update download cache etc.
2. SYSTEM REPAIR: The command repairs or re-syncs system files/state to their expected/default condition rather than changing them to something new e.g. sfc /scannow, DISM /RestoreHealth, chkdsk /f etc.

If the code can't be completely rolledback or requires a restart make rollback_feasible_after_execution False, if it can be completely rolledback make it True. But generate the code for the part that can be rolledback in both cases. 
Add Write-Output before and after every command.""")
            state_update = {"no_of_rollback_security_tries": 0}
            
    else:
        if not state.will_it_restore and state.no_of_rollback_security_tries > 0:
            structured_llm = llm.with_structured_output(RollbackCodeGen)
            output = structured_llm.invoke(f"""The following powershell code:
{state.rollback_code}
was generated to rollback the following powershell code:
{state.ps_code}
but failed the security evaluation and the following feedback was provided:
{state.feedback_if_not}
when the code that was to be rolledback was executed it gave the following output:
{state.code_output}
{"For generating the rollback code check till which line the code was successfully executed and only generate the code for the part that was actually executed and changed something." if not state.code_worked_correctly else ""}

The following information was already stored before the execution of the code to help generate the rollback code:
{state.info_col_output}

Don't rollback the commands in the code that follows the following criteria:
1. TRANSIENT/REGENERATING: The command clears or resets a cache, buffer, temp file, or counter that Windows automatically rebuilds during normal operations such as DNS cache, temp folders, thumbnail/icon/font cache, Delivery Optimization cache, Windows Update download cache etc.
2. SYSTEM REPAIR: The command repairs or re-syncs system files/state to their expected/default condition rather than changing them to something new e.g. sfc /scannow, DISM /RestoreHealth, chkdsk /f etc.

If the code can't be completely rolledback or requires a restart make rollback_feasible_after_execution False, if it can be completely rolledback make it True. But generate the code for the part that can be rolledback in both cases. 
Add Write-Output before and after every command.""")
            
        else:
            structured_llm = llm.with_structured_output(RollbackCodeGen)
            output = structured_llm.invoke(f"""Generate a powershell script to rollback the following powershell code:
{state.ps_code}
when this code was executed it gave the following output:
{state.code_output}
{"For generating the rollback code check till which line the code was successfully executed and only generate the code for the part that was actually executed and changed something." if not state.code_worked_correctly else ""}

The following information was already stored before the execution of the code to help generate the rollback code:
{state.info_col_output}

Don't rollback the commands in the code that follows the following criteria:
1. TRANSIENT/REGENERATING: The command clears or resets a cache, buffer, temp file, or counter that Windows automatically rebuilds during normal operations such as DNS cache, temp folders, thumbnail/icon/font cache, Delivery Optimization cache, Windows Update download cache etc.
2. SYSTEM REPAIR: The command repairs or re-syncs system files/state to their expected/default condition rather than changing them to something new e.g. sfc /scannow, DISM /RestoreHealth, chkdsk /f etc.

If the code can't be completely rolledback or requires a restart make rollback_feasible_after_execution False, if it can be completely rolledback make it True. But generate the code for the part that can be rolledback in both cases. 
Add Write-Output before and after every command.""")
    state_update["rollback_code"] = output.rollback_code
    return state_update
   
class RollbackSecurityAuditor(BaseModel):
    will_it_restore:bool = Field(default=False, description="Check whether the given code follows all the criteria mentioned, if it follows update the field to True. If it doesn't follow these criteria update the field to False.") 
    feedback_if_not:Optional[str] = Field(default = None, description="Feedback for why the code doesn't follow the given criteria or why it wouldn't be able to rollback the given code, you can also include the specific code snippet that has failed the evaluation. Only generate this field if will_it_restore filed is False, otherwise leave the field empty. Also do not put unnecessary commentry like praise etc.")

def rollback_security_auditor(state:State):
    combined = ""
    i=1
    for code, out, feedback in state.rollback_codes_ran:
        combined = combined + (f"""<Rollback Code {i}>
    <Code>
        {code}
    </Code>
    
    <Output>
        {out}
    </Output>
</Rollback Code {i}
""")
        i=i+1
    structured_llm =llm.with_structured_output(RollbackSecurityAuditor)
    output = structured_llm.invoke(f"""Check whether the following code:
{state.rollback_code}
will be able to successfully rollback the following code:
{state.ps_code}
only for the part that was executed which can be determined using the following output:
{state.code_output}
The following information was already stored before executing the above code:
{state.info_col_output}

{f"The following codes were already executed in order to rollback the code but failed in doing that successfully:\n{combined}" if (not state.rollback_code_ran_without_error and state.no_of_rollback_code_retries > 0) else ""}

Also the rollback code must follow the following criteria:
1. It should be able to successfully rollback all the changes that were made by the execution of the given code except for:
    (i) TRANSIENT/REGENERATING: The command clears or resets a cache, buffer, temp file, or counter that Windows automatically rebuilds during normal operations such as DNS cache, temp folders, thumbnail/icon/font cache, Delivery Optimization cache, Windows Update download cache etc.
    (ii) SYSTEM REPAIR: The command repairs or re-syncs system files/state to their expected/default condition rather than changing them to something new e.g. sfc /scannow, DISM /RestoreHealth, chkdsk /f etc.
2. It should not try to install any unauthorized software, or execute any malicious/covert commands.
3. The code should run successfully and should not have any errors in it.

If the code follows update the will_it_restore field to True, if it doesn't follow the above criteria update the will_it_restore field to False and generate feedback on why the code failed the criteria.""")
    state_update = {"will_it_restore":output.will_it_restore}
    if not output.will_it_restore:
        state_update["feedback_if_not"] = output.feedback_if_not
        state_update["no_of_rollback_security_tries"] = state.no_of_rollback_security_tries + 1
    return state_update

def rollback_human_approval(state:State):
    return
####################################################################################
class RollbackCodeRun(BaseModel):
    rollback_code_ran_without_error:bool = Field(default=False, description="")
    feedback_4_rollback_code:Optional[str] = Field(default=None, description="")

def rollback_code_run(state:State):
    combined = ""
    i=1
    for code, out, feedback in state.rollback_codes_ran:
        combined = combined + (f"""<Rollback Code {i}>
    <Code>
        {code}
    </Code>
    
    <Output>
        {out}
    </Output>
</Rollback Code {i}
""")
        i=i+1
    result = subprocess.run(["powershell","-command", state.code_for_verif],capture_output=True,text=True,errors='replace')
    structured_llm = llm.with_structured_output(RollbackCodeRun)
    output = structured_llm.invoke(f"""Check whether the following code:
{state.rollback_code}
which gave these results:
{result}
was executed successfully and was able to rollback the following code(except for criteria mentioned below):
{state.ps_code}
which had given these results:
{state.code_output}

Criteria for which part of the code not to be rolledback:
1. The part that was not actually executed of the code(for example: if there was an error and half part of the code failed to execute, the unexecuted part of the code is to be ignored and only the executed part has to be rolled back), this can be checked using the output of the code.
2. TRANSIENT/REGENERATING: The command clears or resets a cache, buffer, temp file, or counter that Windows automatically rebuilds during normal operations such as DNS cache, temp folders, thumbnail/icon/font cache, Delivery Optimization cache, Windows Update download cache etc.
3. SYSTEM REPAIR: The command repairs or re-syncs system files/state to their expected/default condition rather than changing them to something new e.g. sfc /scannow, DISM /RestoreHealth, chkdsk /f etc.
{f"4. The part that was already successfully rolled back by the following codes \n{combined}" if (not state.rollback_code_ran_without_error and state.no_of_rollback_code_retries > 0) else ""}

If the code was successfully executed and rolledback the given code(except for the criteria mentioned above) update the rollback_code_ran_without_error field to True. If it was unsuccessful in doing so update the field to False and generate a fedback mentioning the reason of failure and how to improve, you may also include the code snippet regarding the failure.""")

    state_update = {"rollback_code_ran_without_error":output.rollback_code_ran_without_error}
    if not output.rollback_code_ran_without_error:
        state_update["feedback_4_rollback_code"] = output.feedback_4_rollback_code
        state_update["no_of_rollback_code_retries"] = state.no_of_rollback_code_retries + 1
        state_update["rollback_codes_ran"] = [state.rollback_code, result, output.feedback_4_rollback_code]
    return state_update

def manual_rollback_instructions(state:State):
    return

