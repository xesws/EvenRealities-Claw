---
name: create-skill
description: Create or revise a reusable personal skill from the user's instructions or a workflow in this conversation. 把刚才的方法保存为可复用的技能。
---
Use the user's goal, corrections and successful steps in the current conversation.
Distinguish reusable preferences from one-time inputs. Omit coordinates, individual
search results, private transcripts and credentials. Give the skill a short stable
lowercase slug and describe when to use it in the user's language. Write the
procedure in that language. Include required inputs, steps using the registered
tools, the expected output and what to do when a required input or tool is missing.
If an important preference is unknown, ask. When explicitly asked to save, call
create_skill. If an existing skill covers the workflow, read it and ask before
replacing it unless the user already requested that edit. You may offer to save
a useful workflow; an offer alone does not authorize a write. Only report success
after the tool confirms it. The new version is available from the next user turn.
