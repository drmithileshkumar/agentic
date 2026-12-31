import Mathlib

-- Agent-generated tactics that advanced or completed each proof.
set_option autoImplicit false

-- 01   ALG_E_01   69fcb424a4fd
theorem ALG_E_01 {G : Type*} [Group G] (a b : G) : (a * b)⁻¹ = b⁻¹ * a⁻¹ := by
  rw [mul_inv_rev]
#print axioms ALG_E_01

-- 02   ALG_E_02   2a2cc919bf6c
theorem ALG_E_02 {G H : Type*} [Group G] [Group H] (f : G →* H) (a : G) :
    f (a⁻¹) = (f a)⁻¹ := by
  have h_main : f a⁻¹ = (f a)⁻¹ := by
    -- Use the property of group homomorphisms that they preserve inverses
    rw [MonoidHom.map_inv]
    <;> simp_all [GroupHom.map_inv]
    <;> try aesop
  have h_final : f a⁻¹ = (f a)⁻¹ := by
    rw [h_main]
    <;> simp_all
  exact h_main
#print axioms ALG_E_02

-- 03   ALG_E_03   9465cf42d683
theorem ALG_E_03 (a b : Int) : (a + b) * (a - b) = a^2 - b^2 := by
  have h_main : (a + b) * (a - b) = a ^ 2 - b ^ 2 := by
    ring_nf
    <;>
    simp [sub_eq_add_neg, add_assoc, add_comm, add_left_comm]
    <;>
    ring_nf
    <;>
    norm_num
    <;>
    linarith
  have h_final : (a + b) * (a - b) = a ^ 2 - b ^ 2 := by
    rw [h_main]
    <;>
    simp_all
  exact h_main
#print axioms ALG_E_03

-- 04   SET_E_01   089448958c3c
theorem SET_E_01 {α : Type*} (A B : Set α) : A ∩ B = B ∩ A := by
  ext x
  simp [Set.mem_inter_iff, and_comm]
#print axioms SET_E_01

-- 05   SET_E_02   1dbd20ebb031
theorem SET_E_02 {α : Type*} (A B C : Set α) : A ∩ (B ∪ C) = (A ∩ B) ∪ (A ∩ C) := by
  have h_main : A ∩ (B ∪ C) = A ∩ B ∪ A ∩ C := by
    apply Set.ext
    intro x
    simp only [Set.mem_inter_iff, Set.mem_union]
    <;>
    tauto
  exact h_main
#print axioms SET_E_02

-- 06   SET_E_03   ad3de261dc9a
theorem SET_E_03 {α : Type*} (A B C : Set α) (h1 : A ⊆ B) (h2 : B ⊆ C) : A ⊆ C := by
  exact Set.Subset.trans h1 h2
#print axioms SET_E_03

-- 07   SET_E_04   cb5b7c8835f0
theorem SET_E_04 {α : Type*} (A B C D : Set α) (h1 : A ⊆ B) (h2 : B ⊆ C) (h3 : C ⊆ D) : A ⊆ D := by
  have h_AC : A ⊆ C := by
    exact h1.trans h2
  exact h_AC.trans h3
#print axioms SET_E_04

-- 09   TOP_E_02   f12b5ebd2279
theorem TOP_E_02 {α β γ : Type*} [TopologicalSpace α] [TopologicalSpace β] [TopologicalSpace γ]
    (f : α → β) (g : β → γ) (hf : Continuous f) (hg : Continuous g) :
    Continuous (g ∘ f) := by
  exact Continuous.comp hg hf
#print axioms TOP_E_02

-- 10   exercise_2_11_3   70eaed172fe8
theorem exercise_2_11_3 {G : Type*} [Group G] [Fintype G]
  (hG : Even (Fintype.card G)) : ∃ x : G, orderOf x = 2 := by
  have h₂ : 2 ∣ Fintype.card G := by
    have h₃ : 2 ∣ Fintype.card G := Even.two_dvd hG
    exact h₃
  have h₃ : ∃ x : G, orderOf x = 2 := by
    apply @exists_prime_orderOf_dvd_card G _ _ 2 (by decide : Fact (Nat.Prime 2)) h₂
  exact h₃
#print axioms exercise_2_11_3

-- 17   LIN_E_01   f93079d7a77b
theorem exercise_1_3 {F V : Type*} [AddCommGroup V] [Field F]
  [Module F V] {v : V} : -(-v) = v := by
  rw [neg_neg]
#print axioms exercise_1_3

-- 27   exercise_3_1_3a   551d98b54777
theorem exercise_3_1_3a {A : Type*} [CommGroup A] (B : Subgroup A) :
  ∀ a b : A ⧸ B, a*b = b*a := by
  intro a b
  have h_main : a * b = b * a := by
    apply mul_comm
  exact h_main
#print axioms exercise_3_1_3a

-- 30   exercise_3_4_5a   99a12ca3e404
theorem exercise_3_4_5a {G : Type*} [Group G]
  (H : Subgroup G) [IsSolvable G] : IsSolvable H := by
  exact inferInstance
#print axioms exercise_3_4_5a

-- 31   exercise_4_4_6a   b6f9e9714fdf
theorem exercise_4_4_6a {G : Type*} [Group G] (H : Subgroup G)
  [H.Characteristic] : H.Normal := by
  exact inferInstance
#print axioms exercise_4_4_6a
