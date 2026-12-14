# SPDX-License-Identifier: MIT
"""JSON-serializable recent diagnostics with constant memory usage."""
class RecentList(list):
 def __init__(self,capacity):
  super().__init__();self.capacity=capacity;self.total=0
 def append(self,item):
  self.total+=1
  if len(self)>=self.capacity:del self[0:max(1,self.capacity//4)]
  super().append(item)
 def summary(self):return {'total':self.total,'retained':len(self),'omitted':self.total-len(self)}
