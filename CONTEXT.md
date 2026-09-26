# HelloMate

HelloMate is a private, owner-controlled assistant that drafts replies in the owner's voice. Its language distinguishes the owner's stable voice from relationship-specific adaptation.

## Language

**Core voice**:
The owner's stable writing manner across conversations, including characteristic tone, phrasing, and reply habits. It is learned only from owner-approved examples.
_Avoid_: Global persona, universal style

**Relationship layer**:
The owner-seeded, per-contact adaptation of the core voice for a particular relationship, such as degree of warmth, formality, teasing, and disclosure. Refinements are suggestions until the owner approves them.
_Avoid_: Per-friend persona, contact voice

**Approved style example**:
A genuine owner-approved message–reply pair that represents the core voice and is eligible to shape future drafts.
_Avoid_: Training message, raw chat sample

**Immediate style learning**:
The use of approved style examples as retrieved context in subsequent drafts, without changing model weights.
_Avoid_: Live fine-tuning, continuous training

**Fine-tuning run**:
An owner-triggered batch update of model weights using approved style examples, permitted only after an evaluation shows improvement over the current draft strategy.
_Avoid_: Scheduled training, automatic retraining
